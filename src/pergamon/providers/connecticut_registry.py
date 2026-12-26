"""Connecticut companies, the people behind them and the liens on them, from the state registry.

The Secretary of the State publishes these tables on data.ct.gov every day. Five of them share a
registry key: companies, principals, agents, filings and name changes. The lien table has no such
key, so a lien is tied to a company by name only.

The portal can only look for letters. A name search therefore asks for every name that holds the
letters of each word, with spaces and punctuation taken out, and then compares whole words here.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from itertools import accumulate
from typing import Annotated, Literal, TypeVar, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    InvalidOptions,
    ResourceNotFound,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
)
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Filing, Organization, Person, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object

HOST = "data.ct.gov"
ALLOWED_HOSTS = (HOST,)
_TIMEOUT_SECONDS = 45.0
_CACHE_SECONDS = 21_600
_MAX_ROWS = 50_000
# Companies of one industry whose liens are looked up by name, and how many fit in one address.
_MAX_COMPANIES = 800
_NAMES_AT_ONCE = 80
_PLAIN_DEBTOR = "replace(replace(upper(debtor_nm_bus),',',''),'.','')"
_MAX_OLD_NAMES = 200
_SQL_WORDS = 6

BUSINESSES = "n7gp-d28j"
PRINCIPALS = "ka36-64k6"
AGENTS = "qh2m-n44y"
FILINGS = "ah3s-bes7"
NAMES = "enwv-52we"
LIENS = "xfev-8smz"

_T = TypeVar("_T", bound=str)

OwnerGroup = Literal["woman", "veteran", "minority", "disability", "lgbtqi"]
LienType = Literal[
    "financing",
    "municipal_tax",
    "federal_tax",
    "state_tax",
    "labor",
    "state_agency",
    "transmitting_utility",
    "public_finance",
    "vessel",
    "aircraft",
    "railroad",
    "attachment",
    "judgment",
]
_OWNER_COLUMNS: dict[OwnerGroup, str] = {
    "woman": "woman_owned_organization",
    "veteran": "veteran_owned_organization",
    "minority": "minority_owned_organization",
    "disability": "org_owned_by_person_s_with",
    "lgbtqi": "organization_is_lgbtqi_owned",
}
_ACTIVE = (
    "Active",
    "Active - Pending Domestication",
    "Active - Pending Conversion",
)
# Reserved names, refused filings and pending changes are neither active nor closed.
_CLOSED = (
    "Forfeited",
    "Dissolved",
    "Withdrawn",
    "Revoked",
    "Cancelled",
    "Merged",
    "Consolidation",
    "Renunciated",
    "Domesticated",
    "Redomesticated",
    "Converted",
    "Converted Out",
)
_LIEN_CODES: dict[LienType, tuple[str, ...]] = {
    "financing": ("OFS", "OFS - LEASE"),
    "municipal_tax": ("MUNICIPAL",),
    "federal_tax": ("IRS",),
    "state_tax": ("DEPT REV SERVS",),
    "labor": ("LABOR",),
    "state_agency": ("STATE",),
    "transmitting_utility": ("TRANS UTILITY",),
    "public_finance": ("PUBLIC-FINANCE",),
    "vessel": ("VESSEL",),
    "aircraft": ("AIRCRAFT",),
    "railroad": ("RAILROAD",),
    "attachment": ("NOTICE OF ATTAC",),
    "judgment": ("JUDGMENT", "JUDGMENT - PERS"),
}
_LIEN_TYPES = {code: name for name, codes in _LIEN_CODES.items() for code in codes}

# Published column to returned field. Address parts are left out where a joined address holds them.
_BUSINESS_FIELDS = {
    "name": "name",
    "accountnumber": "business_id",
    "id": "registry_key",
    "status": "status",
    "sub_status": "sub_status",
    "business_type": "business_type",
    "date_registration": "registered",
    "business_email_address": "email",
    "billingcity": "city",
    "billingstate": "state",
    "billingpostalcode": "zip_code",
    "mailing_address": "mailing_address",
    "mailing_international_address": "mailing_address_abroad",
    "mail_jurisdiction": "mailing_address_in_home_country",
    **{column: f"{group}_owned" for group, column in _OWNER_COLUMNS.items()},
    "category_survey_email_address": "survey_email",
    "annual_report_due_date": "annual_report_due",
    "citizenship": "citizenship",
    "formation_place": "formation_place",
    "state_or_territory_formation": "formation_state",
    "country_formation": "formation_country",
    "business_name_in_state_country": "name_where_formed",
    "began_transacting_in_ct": "began_business_in_connecticut",
    "date_of_organization_meeting": "organization_meeting",
    "dissolution_date": "dissolved",
    "reason_for_administrative": "reason_dissolved_by_state",
    "total_authorized_shares": "authorized_shares",
    "office_jurisdiction_address": "office_where_formed",
    "mailing_jurisdiction_address": "mailing_address_where_formed",
    "record_address": "records_address",
}
_BUSINESS_STREET = (
    "billingstreet",
    "billing_unit",
    "billingcity",
    "billingstate",
    "billingpostalcode",
    "billingcountry",
)
_PERSON_STREET = tuple(
    f"business_{part}"
    for part in (
        "street_address_1",
        "street_address_2",
        "street_address_3",
        "city",
        "state",
        "zip_code",
        "country",
    )
)
_HOME = tuple(
    f"residence_{part}"
    for part in (
        "street_address",
        "street_address_1",
        "street_address_2",
        "city",
        "state",
        "zip_code",
        "country",
    )
)
_FILING_FIELDS = {
    "name": "filing_number",
    "filing_date": "filed",
    "effective_date": "effective",
    "type": "category",
    "filing_type": "document",
    "report_year": "report_year",
    "organizer_name": "organizer",
    "organizer_title": "organizer_title",
    "organizer_type": "organizer_type",
    "name_of_incorporator": "incorporator",
    "date_forfeited": "forfeited",
    "physical_filing": "filed_on_paper",
    "volume_type": "volume_type",
    "volume": "volume",
    "start_page": "start_page",
    "pages": "pages",
}
_NAME_FIELDS = {
    "business_name_old": "old_name",
    "business_name_new": "new_name",
    "name_change_date": "changed",
}
_LIEN_FILING_FIELDS = {
    "id_ucc_flng_nbr": "filing_number",
    "cd_flng_type": "document",
    "dt_accept": "filed",
    "cd_volume": "volume",
    "cd_start_page": "start_page",
    "qt_pages": "pages",
}
# A filing that ends a lien, and one that takes such a filing back.
_LIEN_ENDINGS = {
    "RELEASE": "release",
    "RELEASE ORIG": "release",
    "RELEASE RFIL": "release",
    "TERMINATION": "termination",
    "WITHDRAW NOTICE": "withdrawal",
}
_LIEN_REVIVALS = {"REVOKE RELEASE", "WITHDRW RELEASE"}
_WHOLE_NUMBERS = {"authorized_shares", "volume", "start_page", "pages"}

_HOME_LABEL = "This is published as a home address."
_HOME_OFFICE_LABEL = "This is published as a home address. It is also the business address."
_HIDDEN_HOME_LABEL = "A home address is published. Set include_home_addresses to true to see it."
_MAYBE_HOME_LABEL = "This party is a person. The address may be a home."
_SAME_HOME_LABEL = "A principal or agent also gives this as a home address."
_MAILBOX_LABEL = "This looks like a personal mailbox."
_PHONE_LABEL = "The agent is a person. This may be a personal phone."
_FILER_LABEL = "This is a filing service. The real lender is not named here."
_MAILBOXES = frozenset(
    "gmail.com yahoo.com hotmail.com outlook.com aol.com icloud.com live.com msn.com me.com "
    "mac.com ymail.com comcast.net sbcglobal.net att.net optonline.net optimum.net snet.net "
    "protonmail.com proton.me charter.net cox.net verizon.net".split()
)
_BLANKS = {"NONE", "NO INFORMATION PROVIDED", "UNITED STATES", "USA", "US"}
_LEGAL_ENDING = re.compile(r"\b(LLC|LLP|LP|INC|CORP|CORPORATION|LTD|COMPANY|TRUST|BANK)\b")

_TOWN = Field(
    default=None,
    min_length=2,
    max_length=60,
    description=(
        "City or town in the address, such as Stamford or W. Hartford. A village such as "
        "Unionville is listed under its own name."
    ),
)
_LIMIT = Field(default=20, ge=1, le=100, description="Rows to return.")
_OFFSET = Field(default=0, ge=0, le=100_000, description="Rows to skip, for paging.")


def _some_letters(value: str | None) -> str | None:
    if value is not None and not _words(value):
        raise ValueError("Use at least one letter or number of the name")
    return value


def _some_town(value: str | None) -> str | None:
    if value is None:
        return value
    if not _town_words(value):
        raise ValueError("Use the name of a town, not a number")
    if re.search(r",\s*[A-Z]{2}$", _town_alone(value)):
        raise ValueError("Give the town without its state")
    return value


_HOMES = Field(
    default=False,
    description=(
        "Add the published home addresses of people. Without it, a person who has one is only "
        "marked. Companies always show their addresses."
    ),
)


class BusinessSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the company name, now or before a name change. Any order works.",
    )
    town: str | None = _TOWN
    state: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z]{2}$",
        description="Two-letter state of the business address. CT leaves out other states.",
    )
    zip_code: str | None = Field(
        default=None, pattern=r"^\d{5}$", description="ZIP code of the business address."
    )
    industry: (
        Annotated[str, Field(min_length=2, max_length=80)]
        | Annotated[list[Annotated[str, Field(min_length=2, max_length=80)]], Field(max_length=10)]
        | None
    ) = Field(
        default=None,
        description=(
            "Industry words such as restaurants or roofing, or a NAICS code of 2 to 6 digits such "
            "as 7225. A list finds any of them."
        ),
    )
    registered_from: date | None = Field(
        default=None, description="Registered in Connecticut on or after this date."
    )
    registered_to: date | None = Field(
        default=None, description="Registered in Connecticut on or before this date."
    )
    owned_by: OwnerGroup | Annotated[list[OwnerGroup], Field(max_length=5)] | None = Field(
        default=None,
        description="Owner group that the company reports. With a list, every one must hold.",
    )
    formed_in: Literal["connecticut", "elsewhere"] | None = Field(
        default=None,
        description=(
            "connecticut means the company was formed there. elsewhere finds companies from other "
            "states and countries that registered to do business in Connecticut."
        ),
    )
    has_email: bool | None = Field(
        default=None, description="Only companies with a published email, or only those without."
    )
    status: Literal["active", "closed", "any"] = Field(
        default="active",
        description=(
            "closed covers dissolved, forfeited, withdrawn, merged and the like. any also finds "
            "reserved names, refused filings and pending changes."
        ),
    )
    include_details: bool = Field(
        default=False,
        description="Add the principals and the agent of each company, with their contact details.",
    )
    include_home_addresses: bool = _HOMES
    limit: int = _LIMIT
    offset: int = _OFFSET

    _letters = field_validator("name")(_some_letters)
    _town = field_validator("town")(_some_town)

    @model_validator(mode="after")
    def check_dates(self) -> BusinessSearch:
        if self.registered_from and self.registered_to:
            _in_order(self.registered_from, self.registered_to, "registered")
        return self


class BusinessGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    business_id: str = Field(
        pattern=r"^((US-CT\.BER:)?\d{4,7}|[0-9A-Za-z]{18})$",
        description=(
            "The 7-digit business ID such as 0251971, also written US-CT.BER:0251971, or the "
            "18-character registry_key. businesses.search returns both."
        ),
    )
    filing_limit: int = Field(
        default=25, ge=0, le=1_000, description="How many filings to return, newest first."
    )
    include_home_addresses: bool = _HOMES


class PrincipalSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str = Field(
        min_length=2,
        max_length=120,
        description=(
            "First and last name of a person, or the name of a company that owns or runs other "
            "companies. Use the legal first name and leave out the middle name."
        ),
    )
    role: Literal["principal", "agent"] = Field(
        default="principal",
        description=(
            "principal covers officers, directors, members, managers and partners. agent covers "
            "the person or firm that accepts legal papers for the company."
        ),
    )
    town: str | None = _TOWN
    include_home_addresses: bool = _HOMES
    limit: int = _LIMIT
    offset: int = _OFFSET

    _letters = field_validator("name")(_some_letters)
    _town = field_validator("town")(_some_town)


LenderType = Literal[
    "equipment", "office_equipment", "bank", "advance_funder", "agent", "government", "other"
]
# Parts of lender names, tested in this order. Wells Fargo Equipment Finance is no bank here.
_LENDER_KINDS: dict[str, tuple[str, ...]] = {
    "agent": ("AS REPRESENTATIVE", "CORPORATION SERVICE COMPANY", "C T CORPORATION", "CHTD COMP"),
    "government": (
        "SMALL BUSINESS ADMINISTRATION",
        "COLLECTOR",
        "TAX DEPARTMENT",
        "REVENUE",
        "STATE OF CONNECTICUT",
        "STATE OF CT",
        "CITY OF ",
        "TOWN OF ",
        "BOROUGH OF ",
        "IRS ",
        "INTERNAL REV",
    ),
    "office_equipment": (
        "XEROX",
        "CANON FIN",
        "CANON SOL",
        "KONICA",
        "RICOH",
        "PITNEY",
        "TOSHIBA",
        "DELL FIN",
        "HEWLETT",
        "IBM CREDIT",
        "CISCO SYS",
    ),
    "equipment": (
        "EQUIPMENT",
        "LEASING",
        " LEASE",
        "MACHINE",
        " TOOL",
        "KUBOTA",
        "DEERE",
        "CATERPILLAR",
        "KOMATSU",
        "CNH ",
        "AGCO",
        "MAHINDRA",
        "VFS ",
        "VOLVO",
        "HITACHI",
        "DOOSAN",
        "TOYOTA INDUSTRIES",
        "HYSTER",
        "SNAP-ON",
        "HAAS",
        "MAZAK",
        "MORI SEIKI",
        "TRUMPF",
        "AMADA",
        "DE LAGE",
        "DLL ",
        "LEAF CAPITAL",
        "MARLIN",
        "NAVITAS",
        "NORTH MILL",
        "ASCENTIUM",
        "BALBOA",
        "FINANCIAL PACIFIC",
        "COMMERCIAL CREDIT GROUP",
        "AUXILIOR",
        "SHEFFIELD FIN",
        "VENDOR FIN",
        "HENRY SCHEIN",
        "PATTERSON DENTAL",
    ),
    "bank": ("BANK", "BANC ", "CREDIT UNION", "SAVINGS", "TRUST COMPANY", "FARM CREDIT"),
    "advance_funder": ("ADVANCE", "FUNDING", "MERCHANT", "FACTOR"),
}


def _lender_kind(name: str) -> str:
    upper = f"{name.upper()} "
    return next(
        (kind for kind, parts in _LENDER_KINDS.items() if any(p in upper for p in parts)), "other"
    )


class LienSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    debtor: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the name of the borrower or taxpayer.",
    )
    secured_party: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the name of the lender or lessor, such as Kubota Credit or Webster Bank. "
            "The table writes IRS for the federal tax office. For tax liens use lien_type."
        ),
    )
    lien_number: str | None = Field(
        default=None, pattern=r"^[0-9A-Za-z]{4,10}$", description="Number of a lien or a filing."
    )
    lien_type: LienType | Annotated[list[LienType], Field(max_length=13)] | None = Field(
        default=None,
        description=(
            "financing covers loans, credit lines and equipment leases. labor covers unpaid "
            "unemployment tax. state_agency covers state development loans."
        ),
    )
    lender_type: LenderType | Annotated[list[LenderType], Field(max_length=6)] | None = Field(
        default=None,
        description=(
            "Kind of lender, read from its name. equipment is a maker's finance arm or an "
            "equipment lessor, such as Kubota Credit. office_equipment is copiers and computers. "
            "advance_funder is a short-term funder or factor. agent files for a lender that "
            "stays unnamed."
        ),
    )
    industry: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description=(
            "Industry of the debtor, such as woodwork or machine shops, or a NAICS code. Finds "
            "liens on active Connecticut companies that report that industry."
        ),
    )
    debtor_type: Literal["business", "person", "any"] = Field(
        default="business",
        description="Whether the debtor is a company or a private person. Set any for both.",
    )
    town: str | None = _TOWN
    filed_from: date | None = Field(
        default=None, description="Lien first filed on or after this date."
    )
    filed_to: date | None = Field(
        default=None, description="Lien first filed on or before this date."
    )
    lapses_from: date | None = Field(
        default=None, description="Lien ends on or after this date unless it is renewed."
    )
    lapses_to: date | None = Field(
        default=None, description="Lien ends on or before this date unless it is renewed."
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    _letters = field_validator("debtor", "secured_party")(_some_letters)
    _town = field_validator("town")(_some_town)

    @model_validator(mode="after")
    def check_dates(self) -> LienSearch:
        if self.industry and self.debtor_type != "business":
            raise ValueError("industry finds companies, so leave debtor_type at business")
        if self.filed_from and self.filed_to:
            _in_order(self.filed_from, self.filed_to, "filed")
        if self.lapses_from and self.lapses_to:
            _in_order(self.lapses_from, self.lapses_to, "lapses")
        return self


def _listed(value: _T | list[_T] | None) -> list[_T]:
    return value if isinstance(value, list) else [value] if value else []


def _in_order(first: date, last: date, what: str) -> None:
    if first > last:
        raise ValueError(f"{what}_from is after {what}_to")


# Names

_FILLERS = frozenset(("THE", "OF"))
_ENDINGS = frozenset(
    "INC LLC LLP LP LTD LIMITED PARTNERSHIP CORP CORPORATION CO COMPANY PLLC PC NA JR SR".split()
)
_SHORT_FORMS = {"SAINT": "ST", "MOUNT": "MT", "FORT": "FT"}


def _fold(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text)
    return "".join(c for c in plain if not unicodedata.combining(c)).upper()


def _words(text: str) -> list[str]:
    """Split a name so that O'Brien, L.L.C., M & T and Saint read the same however typed."""
    words: list[str] = []
    after_letter = False
    text = re.sub(r"['\u2019`.\ufffd]", "", _fold(text))
    text = re.sub(r"\b([A-Z]{1,2}) ?& ?(?=[A-Z]\b)", r"\1", text)  # AT&T and M & T
    for word in re.findall(r"[A-Z0-9]+", text):
        letter = len(word) == 1 and word.isalpha()
        if word == "AND":
            continue
        if letter and after_letter:
            words[-1] += word
        else:
            words.append(_SHORT_FORMS.get(word, word))
        after_letter = letter
    return words


def _joins(words: Sequence[str], *, person: bool) -> dict[str, Sequence[str]]:
    """Neighbours that may be written as one word, as in HEALTH CARE, U HAUL and A 1.

    In the name of a person a single letter stays apart, so Robert A is not Roberta. O BRIEN and
    D ANGELO are the exception.
    """
    apart = person and not _LEGAL_ENDING.search(" ".join(words))
    runs = [words[i : i + size] for size in (2, 3) for i in range(len(words) - size + 1)]
    return {
        "".join(run): run
        for run in runs
        if not apart
        or run[0] in ("O", "D", "L")
        or not any(len(word) == 1 and word.isalpha() for word in run)
    }


def _core(words: Sequence[str]) -> list[str]:
    """The words that tell a name apart, without fillers and the legal ending."""
    kept = [word for word in words if word not in _FILLERS] or [*words]
    while len(kept) > 1 and kept[-1] in _ENDINGS:
        kept.pop()
    return kept


# Marks that a name can hold inside a word, as in A/C, U-HAUL and O'BRIEN. The portal writes the
# last one where it lost a curly apostrophe or an accented letter.
_MARKS = " .'&-/,()+\"`\u2019\ufffd"


def _letters(column: str) -> str:
    out = f"replace(upper({column}),' AND ','')"
    for mark in _MARKS:
        out = f"replace({out},{_quote(mark)},'')"
    return out


class _Wanted:
    """The words of a typed name. ``person`` needs whole words and skips middle initials."""

    def __init__(self, text: str, *, person: bool) -> None:
        self.typed = _words(text)
        self.core = _core(self.typed)
        long = [word for word in self.core if len(word) > 1]
        self.words = long if person and len(long) > 1 else self.core
        self.person = person
        self.joined = _joins(self.typed, person=person)

    def rank(self, name: str) -> int | None:
        """How near a name is: 0 the same, 1 but for its ending, 2 starts so, 3 holds the words.

        None means that a word is missing.
        """
        words = _words(name)
        have = {*words, *_joins(words, person=self.person)}
        starts = [word for word in words if word not in _ENDINGS]
        if not all(
            word in have
            or any(word in run and joined in have for joined, run in self.joined.items())
            or (not self.person and word + "S" in have)
            or (not self.person and len(word) > 3 and any(w.startswith(word) for w in starts))
            for word in self.words
        ):
            return None
        core, typed = _core(words), "".join(self.core)
        if "".join(words) == "".join(self.typed):
            return 0
        if "".join(core) == typed:
            return 1
        return 2 if typed in accumulate(core) else 3

    def sql(self, column: str) -> str:
        """Every name with these letters. It finds too many, and ``rank`` drops those."""
        long = {short: word for word, short in _SHORT_FORMS.items()}
        return _all(
            _any(f"{_letters(column)} like '%{form}%'" for form in (word, long.get(word)) if form)
            for word in sorted(self.words, key=len, reverse=True)[:_SQL_WORDS]
        )


def _quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _all(conditions: Iterable[str]) -> str:
    return " and ".join(conditions)


def _any(conditions: Iterable[str]) -> str:
    return f"({' or '.join(conditions)})"


def _in(column: str, values: Iterable[str]) -> str:
    return f"{column} in ({','.join(map(_quote, values))})"


_DIRECTIONS = {"NORTH": ("N", "NO"), "SOUTH": ("S", "SO"), "EAST": ("E",), "WEST": ("W",)}


def _town_alone(town: str) -> str:
    """The town without its title, ZIP code and Connecticut."""
    town = re.sub(r"[\s,\d-]+$", "", _fold(town))
    return re.sub(r"^(TOWN|CITY) OF |[,\s]+(CT|CONN|CONNECTICUT)\.?$", "", town)


def _town_words(town: str) -> list[str]:
    words = re.findall(r"[A-Z]+", _town_alone(town))
    if not words:
        return []
    first = next((name for name, short in _DIRECTIONS.items() if words[0] in short), words[0])
    return [first, *words[1:]]


def _town_sql(column: str, town: str) -> str:
    """Match WEST HARTFORD, W. Hartford, WESTHARTFORD and Hartford, CT 06103."""
    first, *rest = _town_words(town)
    letters = f"upper({column})"
    for mark in " .,":
        letters = f"replace({letters},'{mark}','')"
    starts = (first, *_DIRECTIONS.get(first, ())) if rest else (first,)
    names = ["".join((start, *rest)) for start in starts]
    return _any([_in(letters, names), *(f"{letters} like '{name}CT%'" for name in names)])


_WORD_ENDING = re.compile(r"(?<=\w{4})(IES|ERS?|ING|S|Y)$")
_WORD_FORMS = ("", "S", "Y", "IES", "ER", "ERS", "ING")
_MORE_FORMS = {"AUTO": ("AUTOMOTIVE", "AUTOMOBILE"), "LAW": ("LAWYERS",)}


def _industry_word(word: str) -> str:
    """Match a word from its start. A short one must end there too, so car is not carpentry."""
    title = "upper(naics_code)"
    for mark in "-/,()":
        title = f"replace({title},'{mark}',' ')"
    stem = _WORD_ENDING.sub("", word)
    if len(stem) > 4:
        return f"' '||{title} like '% {stem}%'"
    if re.fullmatch(r"\w\w[^S]S", word):
        stem = word[:-1]
    forms = (*(stem + ending for ending in _WORD_FORMS), *_MORE_FORMS.get(stem, ()))
    whole = _any(f"' '||{title}||' ' like '% {form} %'" for form in forms)
    return f"upper(naics_code) like '%{stem}%' and {whole}"  # The first test is for speed.


def _industry_sql(industry: str) -> str:
    if re.fullmatch(r"\d{2,6}", industry):
        return _any(
            (
                f"naics_code like '{industry}%'",
                f"naics_code like '%({industry}%'",
                f"naics_sub_code like '{industry}%'",
            )
        )
    # The official titles say manufacturing where people say makers.
    words = [
        "MANUFACTURING" if word in ("MAKER", "MAKERS") else word
        for word in _words(industry)
        if word not in _FILLERS
    ]
    if not words:
        raise InvalidOptions("industry needs a word such as restaurants, or a NAICS code")
    return _all(map(_industry_word, words))


def _between(column: str, first: date | None, last: date | None) -> list[str]:
    out = [f"{column} >= '{first.isoformat()}'"] if first else []
    return [*out, f"{column} <= '{last.isoformat()}'"] if last else out


# Published values

Row = Mapping[str, JsonValue]
Facts = dict[str, JsonValue]


def _value(value: JsonValue) -> JsonValue:
    """Tidy text, a date without its empty time, or None where the table has no value."""
    if not isinstance(value, str):
        return value
    text = " ".join(value.split())
    if re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+", text):
        text = text[:10]
    return None if text in ("", "0001-01-01", "9999-12-31") else text


def _text(row: Row, column: str) -> str:
    value = _value(row.get(column))
    return value if isinstance(value, str) else ""


def _tidy(*parts: str) -> str | None:
    """One address line without empty parts, filler words or the United States."""
    split = [part.strip() for part in ",".join(parts).split(",")]
    kept = [part for part in split if re.search(r"\w", part) and part.upper() not in _BLANKS]
    return ", ".join(kept) or None


def _joined(row: Row, columns: Sequence[str]) -> str | None:
    return _tidy(*(_text(row, column) for column in columns))


def _facts(row: Row, fields: Mapping[str, str]) -> Facts:
    out: Facts = {}
    for column, field in fields.items():
        value = _value(row.get(column))
        if isinstance(value, str) and field in _WHOLE_NUMBERS:
            value = (int(value) or None) if value.isdecimal() else value
        if isinstance(value, str) and "address" in column and "email" not in column:
            value = _tidy(value)
        out[field] = value
    return out


def _filled(facts: Facts) -> Facts:
    return {field: value for field, value in facts.items() if value not in (None, "", [])}


def _mailbox_label(email: JsonValue) -> str | None:
    host = str(email or "").rpartition("@")[2].lower()
    return _MAILBOX_LABEL if host in _MAILBOXES else None


def _unique(items: Iterable[Facts]) -> list[JsonValue]:
    """Drop repeats. The registry lists some agents and parties several times."""
    out: list[JsonValue] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def _business(row: Row, people: Sequence[Row] = ()) -> Facts:
    facts = _facts(row, _BUSINESS_FIELDS)
    published = _text(row, "naics_code")
    title, code = published, ""
    if found := re.fullmatch(r"(.*?)\s*\(?(\d{2,6})\)?", published):
        title, code = found.groups()
    sub_code = _text(row, "naics_sub_code")
    address = _joined(row, _BUSINESS_STREET)
    homes = {_joined(person, _HOME) for person in people}
    facts |= {
        "address": address,
        "address_label": _SAME_HOME_LABEL if address and address in homes else None,
        "email_label": _mailbox_label(facts["email"]),
        "survey_email_label": _mailbox_label(facts["survey_email"]),
        "industry": title,
        "naics_code": code,
        "naics_sub_code": sub_code if sub_code not in (code, "000000") else None,
        "record_url": _link(BUSINESSES, id=_text(row, "id")),
    }
    return _filled(facts)


def _is_person(row: Row) -> bool:
    name = " ".join(_words(_text(row, "name__c")))
    return bool(_text(row, "firstname")) and not _LEGAL_ENDING.search(name)


def _official(row: Row, homes: bool = True) -> Facts:
    """A principal or an agent. The home of a person is shown only when it is asked for."""
    person = _is_person(row)
    office = _joined(row, _PERSON_STREET)
    home = _joined(row, _HOME) or _tidy(_text(row, "residence_address"))
    abroad = _text(row, "residence_internationaladdress")
    phone = _text(row, "agent_phone")
    email = _text(row, "email")
    label = _HOME_OFFICE_LABEL if home and home == office else _HOME_LABEL
    if person and not homes and (home or abroad):
        home, abroad, label = None, "", _HIDDEN_HOME_LABEL
        hidden = True
    else:
        hidden = False
    return _filled(
        {
            "name": _text(row, "name__c"),
            "party_type": "person" if person else "organization",
            "designation": _text(row, "designation").replace(";", ", "),
            "agent_type": _text(row, "type"),
            "agent_business_id": _text(row, "agent_account_alei").rpartition(":")[2],
            "phone": phone,
            "phone_label": _PHONE_LABEL if phone and person else None,
            "email": email,
            "email_label": _mailbox_label(email),
            "business_address": office,
            "business_address_abroad": _text(row, "business_internationaladdress"),
            "mailing_address": _tidy(_text(row, "mailing_address")),
            "home_address": home,
            "home_address_abroad": abroad,
            "home_address_label": label if home or abroad or hidden else None,
        }
    )


def _party(row: Row, side: str) -> Facts:
    business = _text(row, f"{side}_nm_bus")
    parts = (_text(row, f"{side}_nm_{part}") for part in ("pref", "first", "mid", "last", "suff"))
    name = business or " ".join(filter(None, parts))
    if not name:
        return {}
    address = _joined(row, [f"{side}_ad_{p}" for p in ("str1", "str2", "city", "state", "zip")])
    filer = side == "sec_party" and re.search(r"\bAS\W+REP", name.upper())
    return _filled(
        {
            "name": name,
            "party_type": "organization" if business else "person",
            "party_label": _FILER_LABEL if filer else None,
            "lender_type": _lender_kind(name) if side == "sec_party" and business else None,
            "address": address,
            "address_label": _MAYBE_HOME_LABEL if address and not business else None,
        }
    )


_NAME_PARTS = ("bus", "first", "mid", "last")


def _side(side: str, typed: str) -> tuple[str, Callable[[Row], int | None]]:
    """The query and the rank for the name of one party, a company or a person."""
    company, person = _Wanted(typed, person=False), _Wanted(typed, person=True)
    business, *names = (f"{side}_nm_{part}" for part in _NAME_PARTS)
    full = "||' '||".join(f"coalesce({column},'')" for column in names)
    known: dict[tuple[bool, str], int | None] = {}  # A lender repeats on thousands of rows.

    def rank(row: Row) -> int | None:
        name = _text(row, business) or " ".join(_text(row, column) for column in names)
        key = bool(_text(row, business)), name
        if key not in known:
            known[key] = (company if key[0] else person).rank(name)
        return known[key]

    return person.sql(f"coalesce({business},{full})"), rank


def _lapse_label(status: str, lapse: str | None, filings: Iterable[JsonValue], today: str) -> str:
    """Why a lien may have ended already, or that it has no end date."""
    ends = ""
    for filing in map(as_object, filings):
        document = str(filing.get("document"))
        if document in _LIEN_ENDINGS:
            ends = f"A {_LIEN_ENDINGS[document]} was filed on {filing.get('filed')}."
        elif document in _LIEN_REVIVALS:
            ends = ""
    if ends:
        return f"{ends} The lien has probably ended."
    if status != "Active":
        return f"The state lists this lien as {status.lower()}."
    if lapse is None:
        return "This lien has no end date. It stays until it is released."
    return "This lien is past its lapse date." if lapse < today else ""


def _lien(rows: Sequence[Row], today: str) -> Facts:
    """One lien from its rows. The table repeats a filing for every debtor and secured party."""
    first = rows[0]
    code = _text(first, "tx_lien_descript")
    status = _text(first, "lien_status")
    lapse = _text(first, "dt_lapse") or None
    debtors, lenders = (
        _unique(party for row in rows if (party := _party(row, side)))
        for side in ("debtor", "sec_party")
    )
    filings = _unique(_filled(_facts(row, _LIEN_FILING_FIELDS)) for row in rows)
    number = _text(first, "id_lien_flng_nbr")
    return _filled(
        {
            "lien_number": number,
            "lien_type": _LIEN_TYPES.get(code),
            "lien_type_code": code,
            "status": status,
            "filed": _text(first, "dt_accept"),
            "lapses": lapse,
            "lapse_label": _lapse_label(status, lapse, filings, today),
            "debtors": debtors,
            "debtor_count": len(debtors),
            "secured_parties": lenders,
            "secured_party_count": len(lenders),
            "filings": filings,
            "filing_count": len(filings),
            "record_url": _link(LIENS, id_lien_flng_nbr=number),
        }
    )


def _page_url(table: str) -> str:
    return f"https://{HOST}/d/{table}"


def _link(table: str, **match: str) -> str:
    """A link that opens the published rows behind one record."""
    query = "&".join(f"{column}={value}" for column, value in match.items())
    return f"https://{HOST}/resource/{table}.json?{query}"


def _by(rows: Iterable[Row], column: str) -> dict[str, list[Row]]:
    out: dict[str, list[Row]] = {}
    for row in rows:
        out.setdefault(_text(row, column), []).append(row)
    return out


def _moment(day: JsonValue) -> datetime | None:
    return datetime.fromisoformat(day).replace(tzinfo=UTC) if isinstance(day, str) else None


@dataclass(frozen=True, slots=True)
class _Reply:
    rows: list[Row]
    updated: str | None

    @property
    def cut(self) -> bool:
        return len(self.rows) > _MAX_ROWS


def _unread(what: str) -> UpstreamError:
    return UpstreamError(
        f"The Connecticut registry sent {what}, so this is not evidence that nothing fits"
    )


_COMPANY_NOTE = (
    "Fields without a value are left out. Companies report these facts themselves. Owner groups "
    "come from a voluntary survey, so false can also mean no answer. The email and the address "
    "can belong to an accountant, a filing service or the owner."
)
_LIEN_NOTE = (
    "The table gives no loan amount and no description of the collateral. The lender can hint at "
    "it, as Kubota does for tractors. ORIG FIN STMT is the first filing. Later filings can add, "
    "drop or replace a party, and the table does not say which, so an old lender can still be "
    "listed. A company formed in another state usually has its loan filings in that state. A lien "
    "leaves the table one year after it lapses or is released. Status can stay Active after a "
    "release is filed, so read lapse_label. An amendment can also end a lien, and the table does "
    "not say so. Match debtors on the address too."
)


class ConnecticutRegistryAdapter(SourceAdapter):
    provider_id = "connecticut-registry"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._token = settings.socrata_app_token
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"businesses.search", "businesses.get", "principals.search", "liens.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Connecticut Business Registry",
            description=(
                "Find companies registered in Connecticut with their email, address, industry and "
                "owner groups, the people who run them, and the loans and tax liens on them."
            ),
            homepage=_page_url(BUSINESSES),
            license="Public domain",
            attribution="Connecticut Secretary of the State",
            capabilities=(
                CapabilityDescriptor(
                    id="businesses.search",
                    summary=(
                        "Which companies registered in a Connecticut town lately, in which "
                        "industry, and what is their email and address? Also finds woman, veteran "
                        "and minority owned companies."
                    ),
                    input_model=BusinessSearch,
                ),
                CapabilityDescriptor(
                    id="businesses.get",
                    summary=(
                        "Who owns or runs this Connecticut company, who is its agent, what was it "
                        "called before and what has it filed?"
                    ),
                    input_model=BusinessGet,
                ),
                CapabilityDescriptor(
                    id="principals.search",
                    summary=(
                        "Which Connecticut companies does this person or firm own, run or act as "
                        "agent for?"
                    ),
                    input_model=PrincipalSearch,
                ),
                CapabilityDescriptor(
                    id="liens.search",
                    summary=(
                        "Who lent to this Connecticut company, which companies does this lender "
                        "have a UCC lien on, and when does the lien lapse? Covers equipment loans "
                        "and tax liens."
                    ),
                    input_model=LienSearch,
                ),
            ),
        )

    async def _query(self, table: str, soql: str, *holds: str) -> _Reply:
        """Run one query. The columns in ``holds`` have a value in every row that can match."""
        result = await self._http.get(
            f"https://{HOST}/resource/{table}.json",
            params={"$query": soql},
            headers={"X-App-Token": self._token} if self._token else None,
            allowed_hosts=ALLOWED_HOSTS,
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        try:
            ensure_success(result, provider=self.provider_id)
        except UpstreamRateLimited as exc:
            if self._token:
                raise
            wait = exc.headers.get("Retry-After")
            raise UpstreamRateLimited(
                f"{HOST} is limiting anonymous requests. Wait, or set a free Socrata app token in "
                "PERGAMON_SOCRATA_APP_TOKEN",
                retry_after=int(wait) if wait else None,
                upstream_status=429,
                details={"free_token_help": "https://dev.socrata.com/docs/app-tokens"},
            ) from exc
        except UpstreamRejected as exc:
            reason = " ".join(result.text.split())[:300]
            raise UpstreamRejected(
                f"{exc.message}: {reason}", upstream_status=exc.upstream_status
            ) from exc
        reply = await asyncio.to_thread(result.json)
        rows: list[Row] = [as_object(row) for row in as_list(reply)]
        if any(not _text(row, column) for row in rows for column in holds):
            raise _unread(f"rows without {' or '.join(holds)}")
        try:
            updated = parsedate_to_datetime(result.header("last-modified") or "").date().isoformat()
        except ValueError:
            updated = None
        return _Reply(rows, updated)

    async def _of(self, table: str, column: str, keys: Iterable[str], order: str) -> list[Row]:
        """Every row of these keys."""
        wanted = sorted(set(keys) - {""})
        if not wanted:
            return []
        soql = f"select * where {_in(column, wanted)} order by {order},:id limit {_MAX_ROWS}"
        return (await self._query(table, soql, column)).rows

    async def _people(self, keys: Iterable[str]) -> tuple[list[Row], list[Row]]:
        keys = list(keys)
        principals, agents = await asyncio.gather(
            self._of(PRINCIPALS, "business_id", keys, "name__c"),
            self._of(AGENTS, "business_key", keys, "name__c"),
        )
        return principals, agents

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "businesses.search" and isinstance(options, BusinessSearch):
            return await self._businesses(options)
        if capability_id == "businesses.get" and isinstance(options, BusinessGet):
            return await self._get(options)
        if capability_id == "principals.search" and isinstance(options, PrincipalSearch):
            return await self._principals(options)
        if capability_id == "liens.search" and isinstance(options, LienSearch):
            return await self._liens(options)
        raise UpstreamError(f"{self.provider_id} has no {capability_id}")

    def _list(
        self,
        key: str,
        rows: Sequence[Facts],
        items: Sequence[Primitive],
        total: int | None,
        options: BusinessSearch | PrincipalSearch | LienSearch,
        reply: _Reply,
        note: str,
        tables: Sequence[str],
        extra: Facts | None = None,
    ) -> AdapterResult:
        end = options.offset + len(rows)
        more = bool(rows) and (len(rows) == options.limit if total is None else end < total)
        if not rows and options.offset:
            reason = (
                f"Only the first {_MAX_ROWS:,} rows can be paged. Narrow the search. "
                if total is None
                else "The offset is past the last match. "
            )
            note = reason + note
        data: Facts = {
            key: [*rows],
            "count": len(rows),
            "total": total,
            **(extra or {}),
            "table_updated": reply.updated,
            "note": note,
        }
        return AdapterResult(
            data=data,
            primitives=[*items],
            source_urls=[_page_url(table) for table in tables],
            page=Page(total=total, next_cursor=str(end) if more else None),
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    # businesses.search

    @staticmethod
    def _business_filters(options: BusinessSearch) -> list[str]:
        out = _between("date_registration", options.registered_from, options.registered_to)
        if options.registered_to:
            out.append("date_registration > '0001-01-01'")  # The table writes this for no date.
        # Some companies give only a mailing address, written as street , unit ,city ,state ,...
        places = []
        if options.town:
            town = " ".join(_town_words(options.town))
            places.append((_town_sql("billingcity", options.town), f"%,{town} ,%"))
        if options.state:
            state = options.state.upper()
            places.append((f"upper(billingstate) = '{state}'", f"% ,{state} ,%"))
        if zip_code := options.zip_code:
            places.append((f"billingpostalcode like '{zip_code}%'", f"% ,{zip_code}%"))
        for condition, mailing in places:
            alone = f"billingcity is null and upper(mailing_address) like '{mailing}'"
            out.append(f"({condition} or ({alone}))")
        if options.industry:
            out.append(_any(f"({_industry_sql(one)})" for one in _listed(options.industry)))
        if options.owned_by:
            out += [f"{_OWNER_COLUMNS[group]} = true" for group in _listed(options.owned_by)]
        if options.formed_in:
            where = "Domestic" if options.formed_in == "connecticut" else "Foreign"
            out.append(f"citizenship = '{where}'")
        if options.status != "any":
            out.append(_in("status", _ACTIVE if options.status == "active" else _CLOSED))
        if options.has_email is not None:
            out.append(f"business_email_address is {'not ' if options.has_email else ''}null")
        return out

    async def _named(
        self, options: BusinessSearch, filters: Sequence[str]
    ) -> tuple[list[str], dict[str, str], str, bool]:
        """Keys of the companies with this name now or before, old names, a note, and a cut.

        The nearest name comes first, and the newest company within the same rank.
        """
        wanted = _Wanted(options.name or "", person=False)
        columns = "select id,name,date_registration where "
        first = f"({_letters('name')} like '{''.join(wanted.core)}%') desc"
        order = f" order by {first},date_registration desc,id desc limit {_MAX_ROWS + 1}"
        reply, former = await asyncio.gather(
            self._query(
                BUSINESSES, columns + _all([wanted.sql("name"), *filters]) + order, "id", "name"
            ),
            self._query(
                NAMES,
                f"select unique_key,business_name_old where {wanted.sql('business_name_old')} "
                f"limit {_MAX_ROWS}",
                "business_name_old",
            ),
        )
        ranks = {
            _text(row, "id"): rank
            for row in reply.rows
            if (rank := wanted.rank(_text(row, "name"))) is not None
        }
        old = {
            key: name
            for row in former.rows
            if (key := _text(row, "unique_key"))
            and key not in ranks
            and wanted.rank(name := _text(row, "business_name_old")) is not None
        }
        dates = {_text(row, "id"): _text(row, "date_registration") for row in reply.rows}
        note = "The nearest names come first, and the newest company among equals. "
        if len(old) > _MAX_OLD_NAMES:
            note += f"{len(old):,} former names also fit. Add a word to search them. "
            old = {}
        if old:
            more = await self._query(
                BUSINESSES, columns + _all([_in("id", sorted(old)), *filters]) + order, "id"
            )
            for row in more.rows:
                key = _text(row, "id")
                ranks[key] = wanted.rank(old[key]) or 0
                dates[key] = _text(row, "date_registration")
        keys = sorted(ranks, key=lambda key: (dates[key], key), reverse=True)
        keys.sort(key=lambda key: (ranks[key], key in old))
        return keys, old, note, reply.cut

    async def _businesses(self, options: BusinessSearch) -> AdapterResult:
        filters = self._business_filters(options)
        order = "order by date_registration desc,id desc"
        old: dict[str, str] = {}
        note = ""
        total: int | None
        if options.name:
            keys, old, note, cut = await self._named(options, filters)
            page = keys[options.offset : options.offset + options.limit]
            total = None if cut else len(keys)
            if cut:
                note += _cut_note("names")
            # An empty page still asks for the date of the table.
            reply = await self._query(
                BUSINESSES, f"select * where {_in('id', page or ['-'])}", "id"
            )
            if page and not reply.rows:
                raise _unread("no details for the companies it found")
            reply.rows.sort(key=lambda row: page.index(_text(row, "id")))
        else:
            where = f"where {_all(filters)} " if filters else ""
            page_of = f"limit {options.limit} offset {options.offset}"
            reply, counted = await asyncio.gather(
                self._query(BUSINESSES, f"select * {where}{order} {page_of}", "id"),
                self._query(BUSINESSES, f"select count(*) as total {where}", "total"),
            )
            if not counted.rows:
                raise _unread("no count of the companies")
            total = int(_text(counted.rows[0], "total"))
            if options.offset < total and not reply.rows:
                raise _unread(f"no rows although it counts {total:,}")
        keys = [_text(row, "id") for row in reply.rows]
        tables = [BUSINESSES, *([NAMES] if options.name else [])]
        principals: list[Row] = []
        agents: list[Row] = []
        if options.include_details and keys:
            principals, agents = await self._people(keys)
            tables += [PRINCIPALS, AGENTS]
        runs, serves = _by(principals, "business_id"), _by(agents, "business_key")
        found: list[Facts] = []
        for key, row in zip(keys, reply.rows, strict=True):
            people = runs.get(key, []), serves.get(key, [])
            facts = _business(row, [*people[0], *people[1]])
            if key in old:
                facts["former_name_that_fits"] = old[key]
            if options.include_details:
                facts["principals"] = _unique(
                    _official(one, options.include_home_addresses) for one in people[0]
                )
                facts["agents"] = _unique(
                    _official(one, options.include_home_addresses) for one in people[1]
                )
            found.append(facts)
        if total == 0:
            note = f"No company fits this search. {note}{_business_hints(options)}"
        elif not all(one.isdecimal() for one in _listed(options.industry)):
            note += (
                "Industry words are matched against the NAICS title. About 2 percent of companies "
                "with an industry give only its number, so search the number too. "
            )
        if not options.include_details and found:
            note += "Set include_details to true for principals and agents. "
        items = [self._organization(facts) for facts in found]
        return self._list(
            "businesses", found, items, total, options, reply, note + _COMPANY_NOTE, tables
        )

    def _organization(self, facts: Facts) -> Organization:
        name = str(facts.get("name") or facts["registry_key"])
        address = cast(str | None, facts.get("address"))
        parts = [facts.get(field) for field in ("status", "business_type", "industry", "address")]
        return Organization(
            id=f"{self.provider_id}:{facts['registry_key']}",
            provider=self.provider_id,
            title=name,
            summary=". ".join(str(part) for part in parts if part) or None,
            name=name,
            legal_name=name,
            headquarters=address,
            location=address,
            jurisdiction=cast(str | None, facts.get("formation_state")),
            industry=cast(str | None, facts.get("industry")),
            identifiers={
                "ct_business_id": str(facts.get("business_id") or ""),
                "ct_registry_key": str(facts["registry_key"]),
            },
            url=str(facts["record_url"]),
            published_at=_moment(facts.get("registered")),
            attributes=facts,
        )

    # businesses.get

    async def _get(self, options: BusinessGet) -> AdapterResult:
        asked = options.business_id.rpartition(":")[2]
        column, value = ("id", asked) if len(asked) == 18 else ("accountnumber", asked.zfill(7))
        reply = await self._query(BUSINESSES, f"select * where {column} = '{value}' limit 20", "id")
        if not reply.rows:
            raise ResourceNotFound(
                f"The Connecticut registry has no company with ID {asked}. Find the ID with "
                "businesses.search"
            )
        if len(reply.rows) > 1:
            raise InvalidOptions(
                f"Several companies share the ID {value}. Use the registry_key from "
                "businesses.search"
            )
        row = reply.rows[0]
        key = _text(row, "id")
        (principals, agents), names, filings = await asyncio.gather(
            self._people([key]),
            self._of(NAMES, "unique_key", [key], "name_change_date desc"),
            self._of(FILINGS, "account", [key], "filing_date desc"),
        )
        # The portal puts an empty date first. It belongs with the oldest filings.
        filings = sorted(filings, key=lambda filing: _text(filing, "filing_date"), reverse=True)
        facts = _business(row, [*principals, *agents])
        people = _unique(_official(one, options.include_home_addresses) for one in principals)
        shown = [_filled(_facts(filing, _FILING_FIELDS)) for filing in filings]
        facts |= {
            "principals": people,
            "agents": _unique(_official(one, options.include_home_addresses) for one in agents),
            "name_changes": _unique(_filled(_facts(name, _NAME_FIELDS)) for name in names),
            "filings": [*shown[: options.filing_limit]],
            "filing_count": len(shown),
        }
        note = "" if people else "The registry lists no principal for this company. "
        if not agents:
            note += "It lists no agent. "
        if len(shown) > options.filing_limit:
            note += "Only the newest filings are shown. Raise filing_limit for more. "
        note += "For loans and tax liens, call liens.search with this name as debtor. "
        return AdapterResult(
            data={"business": facts, "table_updated": reply.updated, "note": note + _COMPANY_NOTE},
            primitives=[self._organization(facts)],
            source_urls=[
                _link(BUSINESSES, id=key),
                _link(PRINCIPALS, business_id=key),
                _link(AGENTS, business_key=key),
                _link(NAMES, unique_key=key),
                _link(FILINGS, account=key),
            ],
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    # principals.search

    async def _principals(self, options: PrincipalSearch) -> AdapterResult:
        agent = options.role == "agent"
        table, link = (AGENTS, "business_key") if agent else (PRINCIPALS, "business_id")
        wanted = _Wanted(options.name, person=True)
        where = [wanted.sql("name__c"), f"{link} is not null"]
        if options.town:
            cities = ("business_city", "residence_city", *(("mailing_city",) if agent else ()))
            where.append(_any(_town_sql(city, options.town) for city in cities))
        reply = await self._query(
            table,
            f"select :id as row,{link} as company,name__c where {_all(where)} "
            f"limit {_MAX_ROWS + 1}",
            "row",
            "company",
            "name__c",
        )
        if reply.cut:
            raise InvalidOptions(
                f"More than {_MAX_ROWS:,} names hold these letters. Add another word of the name "
                "or a town"
            )
        # A person can be listed several times for one company, with other addresses or titles.
        matches: dict[tuple[int, str, str], list[str]] = {}
        for row in reply.rows:
            name = _text(row, "name__c")
            if (rank := wanted.rank(name)) is not None:
                pair = rank, " ".join(_words(name)), _text(row, "company")
                matches.setdefault(pair, []).append(_text(row, "row"))
        page = [
            sorted(matches[pair])
            for pair in sorted(matches)[options.offset : options.offset + options.limit]
        ]
        ids = [row for entries in page for row in entries]
        rows = {_text(row, "row"): row for row in await self._rows_by_id(table, ids)}
        chosen = [[rows[row] for row in entries if row in rows] for entries in page]
        chosen = [entries for entries in chosen if entries]
        if page and not chosen:
            raise _unread("no details for the people it found")
        companies = {
            _text(row, "id"): row
            for row in await self._of(BUSINESSES, "id", (_text(r[0], link) for r in chosen), "id")
        }
        found: list[Facts] = []
        for entries in chosen:
            key = _text(entries[0], link)
            main, *others = _unique(
                _official(one, options.include_home_addresses) for one in entries
            )
            company = companies.get(key)
            facts = {"role": options.role, **as_object(main), "other_entries": others}
            facts["company"] = _business(company, entries) if company else None
            facts["record_url"] = _link(table, **{link: key})
            found.append(_filled(facts))
        note = (
            "Two people can share a name. Compare the addresses before you treat them as one. "
            "Closed companies are included, so check the status of each. A second entry for the "
            "same name and company is under other_entries. "
        )
        if not matches:
            note = (
                f"No {options.role} fits this name. Try fewer words or the legal first name, set "
                f"role to {'principal' if agent else 'agent'}, or drop the town. "
            ) + note
        items = [
            self._official_item(facts, _text(entries[0], "row"))
            for facts, entries in zip(found, chosen, strict=True)
        ]
        return self._list(
            "principals",
            found,
            items,
            len(matches),
            options,
            reply,
            note + _COMPANY_NOTE,
            (table, BUSINESSES),
        )

    async def _rows_by_id(self, table: str, ids: Sequence[str]) -> list[Row]:
        if not ids:
            return []
        soql = f"select *,:id as row where {_in(':id', ids)} limit {_MAX_ROWS}"
        return (await self._query(table, soql, "row", "name__c")).rows

    def _official_item(self, facts: Facts, row: str) -> Primitive:
        company = as_object(facts.get("company", {}))
        name = str(facts["name"])
        where = str(company.get("name") or "a company that is not in the registry")
        role = str(facts.get("designation") or facts["role"]).capitalize()
        shared = {
            "id": f"{self.provider_id}:{row}",
            "provider": self.provider_id,
            "title": name,
            "summary": f"{role} of {where}",
            "name": name,
            "identifiers": {"ct_business_id": str(company.get("business_id") or "")},
            "url": str(facts["record_url"]),
            "attributes": facts,
        }
        if facts["party_type"] == "person":
            return Person.model_validate(shared | {"roles": [role], "affiliations": [where]})
        return Organization.model_validate(shared | {"headquarters": facts.get("business_address")})

    # liens.search

    @staticmethod
    def _lien_filters(options: LienSearch) -> list[str]:
        out = _between("filed", options.filed_from, options.filed_to)
        out += _between("dt_lapse", options.lapses_from, options.lapses_to)
        if options.lapses_from:
            out.append("dt_lapse < '9999-01-01'")
        if options.lien_type:
            kinds = _listed(options.lien_type)
            out.append(
                _in("tx_lien_descript", (code for kind in kinds for code in _LIEN_CODES[kind]))
            )
        if options.debtor_type != "any" and not options.lien_number:
            person = "null and debtor_nm_last is not null"
            out.append(
                f"debtor_nm_bus is {person if options.debtor_type == 'person' else 'not null'}"
            )
        if options.town:
            out.append(_town_sql("debtor_ad_city", options.town))
        lenders = set(_listed(options.lender_type))
        if lenders and "other" not in lenders:
            parts = [part for kind in lenders for part in _LENDER_KINDS[kind]]
            name = "upper(sec_party_nm_bus)||' '"
            out.append(_any(f"{name} like '%{part}%'" for part in parts))
        return out

    async def _companies_in(self, industry: str | None, town: str | None) -> list[str]:
        """Names of active companies in an industry. The lien table holds names and no numbers."""
        if not industry:
            return []
        filters = [_industry_sql(industry), "status = 'Active'", "name is not null"]
        if town:
            filters.append(_town_sql("billingcity", town))
        reply = await self._query(
            BUSINESSES,
            f"select name where {_all(filters)} group by name order by name "
            f"limit {_MAX_COMPANIES + 1}",
            "name",
        )
        if len(reply.rows) > _MAX_COMPANIES:
            raise InvalidOptions(
                f"More than {_MAX_COMPANIES} active companies report the industry {industry}. Add "
                "a town, or use a narrower word or NAICS code"
            )
        plain = (_text(row, "name").upper().replace(",", "").replace(".", "") for row in reply.rows)
        return sorted({name.strip() for name in plain} - {""})

    async def _liens(self, options: LienSearch) -> AdapterResult:
        typed = {"debtor": options.debtor, "sec_party": options.secured_party}
        sides = {side: _side(side, name) for side, name in typed.items() if name}
        # A search can match only a later filing, so the date of the first one is added to each row.
        filed, only = "min(dt_accept) over (partition by id_lien_flng_nbr)", ""
        if options.lien_number:
            number = options.lien_number.upper().zfill(10)
            named = f"(id_lien_flng_nbr = '{number}' or id_ucc_flng_nbr = '{number}')"
            if not (sides or options.filed_from or options.filed_to):
                filed, only = "dt_accept", f" where {named}"
        filters = ["id_lien_flng_nbr is not null", *self._lien_filters(options)]
        filters += [named] if options.lien_number else []
        names = [f"{side}_nm_{part}" for side in sides for part in _NAME_PARTS]
        if options.lender_type and "sec_party_nm_bus" not in names:
            names.append("sec_party_nm_bus")
        kept = ",".join(("id_lien_flng_nbr", "tx_lien_descript", "filed", *names))
        companies = await self._companies_in(options.industry, options.town)
        batches = [
            companies[i : i + _NAMES_AT_ONCE] for i in range(0, len(companies), _NAMES_AT_ONCE)
        ]
        if options.industry and not batches:
            raise InvalidOptions(
                f"No active Connecticut company reports the industry {options.industry} here. Use "
                "another word, a NAICS code or a wider place"
            )
        replies = [
            await self._query(
                LIENS,
                f"select *,{filed} as filed{only} |> select {kept} where "
                + _all(
                    [
                        *filters,
                        *([_in(_PLAIN_DEBTOR, batch)] if batch else []),
                        *(sql for sql, _ in sides.values()),
                    ]
                )
                + f" group by {kept} order by filed desc,id_lien_flng_nbr desc "
                f"limit {_MAX_ROWS + 1}",
                "id_lien_flng_nbr",
            )
            for batch in batches or [[]]
        ]
        reply = _Reply(
            sorted(
                (row for part in replies for row in part.rows),
                key=lambda row: (_text(row, "filed"), _text(row, "id_lien_flng_nbr")),
                reverse=True,
            )
            if len(replies) > 1
            else replies[0].rows,
            replies[0].updated,
        )
        wanted_kinds = set(_listed(options.lender_type))
        ranks: dict[str, int] = {}
        types_of: dict[str, str] = {}
        for row in reply.rows:
            if wanted_kinds and _lender_kind(_text(row, "sec_party_nm_bus")) not in wanted_kinds:
                continue
            near = [rank(row) for _, rank in sides.values()]
            if None in near:
                continue
            lien = _text(row, "id_lien_flng_nbr")
            types_of[lien] = _text(row, "tx_lien_descript")
            nearest = (near[0] or 0) if options.debtor else 0
            ranks[lien] = min(nearest, ranks.get(lien, nearest))
        matches = sorted(ranks, key=ranks.__getitem__)  # The rows came newest first.
        page = matches[options.offset : options.offset + options.limit]
        rows = _by(
            await self._of(LIENS, "id_lien_flng_nbr", page, "dt_accept,id_ucc_flng_nbr"),
            "id_lien_flng_nbr",
        )
        today = datetime.now(UTC).date().isoformat()
        found = [_lien(rows[lien], today) for lien in page if lien in rows]
        if page and not found:
            raise _unread("no details for the liens it found")
        types = Counter(_LIEN_TYPES.get(code, code) for code in map(types_of.__getitem__, matches))
        note = _cut_note("rows") if reply.cut else ""
        if options.debtor and matches:
            note += "Liens on the nearest debtor name come first, and the newest among equals. "
        if options.debtor_type == "business" and not options.lien_number:
            note += "Liens on private persons are left out. Set debtor_type to any to add them. "
        if not matches:
            note = (
                "No lien fits this search. That does not prove the company has no debt. Try fewer "
                "words, drop a filter or set debtor_type to any. "
            ) + note
        if companies:
            note += (
                f"industry covers {len(companies)} active companies that report "
                f"{options.industry} to the state, matched on the whole name. A company that gives "
                "no industry is missed. "
            )
        if options.lender_type:
            note += (
                "lender_type is read from the lender's name, so check it. A funder that files "
                "through an agent shows as agent. "
            )
        extra: Facts = {} if reply.cut else {"liens_by_type": dict(types.most_common())}
        return self._list(
            "liens",
            found,
            [self._filing(facts) for facts in found],
            None if reply.cut else len(matches),
            options,
            reply,
            note + _LIEN_NOTE,
            (LIENS,),
            extra,
        )

    def _filing(self, facts: Facts) -> Filing:
        debtors, lenders = (
            [str(as_object(party)["name"]) for party in as_list(facts.get(side, []))]
            for side in ("debtors", "secured_parties")
        )
        debtor = debtors[0] if debtors else "Debtor not named"
        lender = lenders[0] if lenders else "a secured party that is not named"
        number = str(facts["lien_number"])
        return Filing(
            id=f"{self.provider_id}:{number}",
            provider=self.provider_id,
            title=f"Lien on {debtor} held by {lender}",
            summary=f"{facts.get('lien_type')} lien. "
            f"{facts.get('lapse_label') or 'Lapses ' + str(facts.get('lapses')) + '.'}",
            url=str(facts["record_url"]),
            identifiers={"ct_lien_number": number},
            published_at=_moment(facts.get("filed")),
            entity_name=debtor,
            form_type=str(facts["lien_type_code"]),
            filed_at=_moment(facts.get("filed")),
            period_end=_moment(facts.get("lapses")),
            accession_number=number,
            attributes=facts,
        )


def _cut_note(what: str) -> str:
    return (
        f"More than {_MAX_ROWS:,} {what} fit these letters. Only the first {_MAX_ROWS:,} were "
        "checked, so there is no total. Add a word, a town or a date. "
    )


def _business_hints(options: BusinessSearch) -> str:
    hints = "Drop a filter or widen the dates. "
    if options.name:
        hints += "Try fewer words. Some accented letters are broken in the table. "
    if options.status == "active":
        hints += "Only active companies were searched. Set status to any for closed ones. "
    if options.town:
        hints += "Check the town, because a village is listed under its own name. "
    if options.industry:
        hints += "Try a NAICS code or another word for the industry. "
    if options.owned_by:
        hints += "Many companies skip the owner survey. "
    return hints


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [ConnecticutRegistryAdapter(settings, http)]
