"""Companies in the registers of six states, with the people they name.

``state_company_files`` says what Texas and Iowa post. The rest of this note is about the others.

Each state posts its register on its own Socrata portal and refreshes it every day or every week.

- New York has one row per active company. Closed companies, former names, legal names behind a
  fictitious name and most chief executives are only in its filing tables, which share the state's
  company number. The filing addresses skip many companies, so names are looked up in both.
- Oregon has one row per address of an active business. Members, managers and officers are only in
  the monthly lists of new businesses and in the nonprofit list.
- Colorado has one row per company, active or not, and a second table for trade names.
- Pennsylvania has one row per person or firm named by a registered business. It has more than four
  million rows, so names go through its word index.

A name search works as in ``connecticut_registry``. It asks for every name that holds the letters
of each word and compares whole words here. The filing tables are too large for that, so their word
index is used instead.

New York numbers its assumed names in a series of their own that overlaps the company numbers. Those
rows would link a brand to the wrong company, so they are left out everywhere.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from itertools import product
from typing import Annotated, Any, Literal, NoReturn, cast

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from pergamon.banks import US_STATES
from pergamon.company_names import LEGAL_ENDING as _LEGAL_ENDING
from pergamon.company_names import MATCHES
from pergamon.company_names import WantedName as _Wanted
from pergamon.company_names import fold as _fold
from pergamon.company_names import name_words as _words
from pergamon.company_names import spelled as _spelled
from pergamon.company_names import sql_letters as _letters
from pergamon.company_names import sql_text as _quote
from pergamon.company_names import swapped as _swapped
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    PergamonError,
    ResourceNotFound,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
)
from pergamon.http import HttpGateway, ensure_success, note_errors, note_unread
from pergamon.primitives import Organization, Person, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.connecticut_registry import _in
from pergamon.providers.state_company_files import (
    IOWA_HOST,
    IOWA_PAGE,
    TEXAS_CHARTERS,
    TEXAS_COUNTIES,
    TEXAS_RIGHTS,
    TEXAS_TYPES,
    IowaFile,
    load_iowa,
)
from pergamon.providers.utils import as_list, as_object, unread_note

PROVIDER = "state-company-registers"
_TIMEOUT_SECONDS = 45.0
_CACHE_SECONDS = 21_600
_MAX_ROWS = 20_000
_MAX_FILINGS = 40_000
_FILINGS_SECONDS = 9.0
_MAX_OLD_NAMES = 200
_MAX_OFFICES = 1_000
_MAX_OFFSET = 10_000

StateCode = Literal["NY", "OR", "CO", "TX", "IA", "PA"]
CompanyType = Literal["llc", "corporation", "nonprofit", "partnership", "trade_name"]
Role = Literal["principal", "agent", "mail_contact"]
Row = Mapping[str, JsonValue]
Facts = dict[str, JsonValue]

_NAMES: dict[StateCode, str] = {
    "NY": "New York",
    "OR": "Oregon",
    "CO": "Colorado",
    "TX": "Texas",
    "IA": "Iowa",
    "PA": "Pennsylvania",
}
_HOSTS: dict[StateCode, str] = {
    "NY": "data.ny.gov",
    "OR": "data.oregon.gov",
    "CO": "data.colorado.gov",
    "TX": "data.texas.gov",
    "IA": IOWA_HOST,
    "PA": "data.pa.gov",
}
ALLOWED_HOSTS = tuple(_HOSTS.values())
_OFFICES: dict[StateCode, str] = {
    "NY": "New York State Department of State",
    "OR": "Oregon Secretary of State Corporation Division",
    "CO": "Colorado Department of State",
    "TX": "Texas Comptroller of Public Accounts",
    "IA": "Iowa Secretary of State",
    "PA": "Pennsylvania Department of State",
}

NY_FILINGS, NY_STATUS, NY_PLACES = "63wc-4exh", "3gg2-jgnp", "2tms-hftb"
NY_STOCK, NY_RECENT = "kiwr-v7e8", "k4vb-judh"
_NY_LAST_OFFICE = "2022-01-01"  # No newer statement gives one.
OR_COUNTIES, OR_NONPROFITS, OR_LAST_MONTH = "6g49-bcrm", "8kyv-b2kw", "esjy-u4fc"
# The lists of new businesses. Each one is replaced a year later, so August can be last year's.
OR_MONTHS = (
    "v44b-kxkg rzbk-bycp iqk5-vk9d 5qwt-pfng qnw2-qahx i8h7-mn6v 395d-muju 88m7-zvdw ddus-tiqp "
    "9vys-vbud tu37-gsxb fizx-mxwm"
).split()
_OR_LISTED_DAYS = 400
CO_HISTORY = "casm-dbbj"


def _block(prefix: str) -> tuple[str, ...]:
    return tuple(f"{prefix}{part}" for part in ("address_1", "address_2", "city", "state", "zip"))


def _co_block(prefix: str) -> tuple[str, ...]:
    parts = ("address1", "address2", "city", "state", "zipcode", "country")
    return tuple(f"{prefix}{part}" for part in parts)


@dataclass(frozen=True, slots=True)
class _Table:
    """A table of companies. An address is two street columns, city, state, ZIP code and country.

    New York and Oregon give no country in these tables.
    """

    state: StateCode
    dataset: str
    key: str
    name: str
    day: str
    address: tuple[str, ...]
    mailing: tuple[str, ...] = ()
    others: tuple[tuple[str, ...], ...] = ()
    many_rows: bool = False


ACTIVE = _Table(
    "NY",
    "n9v6-gdp6",
    "dos_id",
    "current_entity_name",
    "initial_dos_filing_date",
    _block("location_"),
    _block("dos_process_"),
    (_block("registered_agent_"), _block("chairman_")),
)
BUSINESSES = _Table(
    "OR",
    "tckn-sxa6",
    "registry_number",
    "business_name",
    "registry_date",
    ("address", "address_continued", "city", "state", "zip"),
    many_rows=True,
)
ENTITIES = _Table(
    "CO",
    "4ykn-tg5h",
    "entityid",
    "entityname",
    "entityformdate",
    _co_block("principal"),
    _co_block("mailing"),
    (_co_block("agentprincipal"), _co_block("agentmailing")),
)
TRADE_NAMES = _Table(
    "CO",
    "u7sb-g482",
    "mastertradenameid",
    "tradenamedescription",
    "dateadded",
    _co_block(""),
    _co_block("mailing"),
)
TAXPAYERS = _Table(
    "TX",
    "9cir-efmm",
    "taxpayer_number",
    "taxpayer_name",
    # Half a million partnerships and companies from elsewhere have no charter in Texas.
    "coalesce(sos_charter_date,responsibility_beginning_date)",
    ("taxpayer_address", "", "taxpayer_city", "taxpayer_state", "taxpayer_zip"),
    many_rows=True,
)
IOWA = _Table(
    "IA",
    "554",
    "corp_number",
    "legal_name",
    "effective_date",
    tuple(f"ho_{part}" for part in ("address_1", "address_2", "city", "state", "zip", "country")),
    (),
    (tuple(f"ra_{part}" for part in ("address_1", "address_2", "city", "state", "zip")),),
)
REGISTERED = _Table(
    "PA",
    "xvd7-5r2c",
    "filing_number",
    "business_name_source_",
    "creationdate",
    ("address_line1", "address_line2", "city", "state", "zip"),
    many_rows=True,
)
_PA_FORMS = 6
_PA_KIND = "upper(typeofbusinessregistration)"
_PA_NO_DAY = "1753-01-01"  # Stands where the state has no date.
_TABLES: dict[StateCode, tuple[_Table, ...]] = {
    "NY": (ACTIVE,),
    "OR": (BUSINESSES,),
    "CO": (ENTITIES, TRADE_NAMES),
    "TX": (TAXPAYERS,),
    "IA": (IOWA,),
    "PA": (REGISTERED,),
}

# The first filing of each code shows what it stands for.
_CO_TYPES = {
    "DLLC": "LIMITED LIABILITY COMPANY",
    "DPC": "CORPORATION",
    "DPC-PBC": "PUBLIC BENEFIT CORPORATION",
    "DNC": "NONPROFIT CORPORATION",
    "FLLC": "FOREIGN LIMITED LIABILITY COMPANY",
    "FPC": "FOREIGN CORPORATION",
    "FNC": "FOREIGN NONPROFIT CORPORATION",
    "DLP": "LIMITED PARTNERSHIP",
    "DLLP": "LIMITED LIABILITY PARTNERSHIP",
    "DLLLP": "LIMITED LIABILITY LIMITED PARTNERSHIP",
    "FLP": "FOREIGN LIMITED PARTNERSHIP",
    "FLLP": "FOREIGN LIMITED LIABILITY PARTNERSHIP",
    "FLLLP": "FOREIGN LIMITED LIABILITY LIMITED PARTNERSHIP",
    "GP": "GENERAL PARTNERSHIP",
    "DLPA": "LIMITED PARTNERSHIP ASSOCIATION",
    "FLPA": "FOREIGN LIMITED PARTNERSHIP ASSOCIATION",
    "DC55": "COOPERATIVE UNDER ARTICLE 55",
    "DC55-PBC": "PUBLIC BENEFIT COOPERATIVE UNDER ARTICLE 55",
    "DC56": "COOPERATIVE UNDER ARTICLE 56",
    "DC56-PBC": "PUBLIC BENEFIT COOPERATIVE UNDER ARTICLE 56",
    "DLCA": "LIMITED COOPERATIVE ASSOCIATION",
    "DLCA-PBC": "PUBLIC BENEFIT LIMITED COOPERATIVE ASSOCIATION",
    "FLCA": "FOREIGN LIMITED COOPERATIVE ASSOCIATION",
    "FCOOP": "FOREIGN COOPERATIVE",
    "FO": "OTHER FOREIGN ENTITY",
    "UNA": "UNINCORPORATED NONPROFIT ASSOCIATION",
    "CS": "CORPORATION SOLE",
    "CU": "CREDIT UNION",
    "SL": "SAVINGS AND LOAN ASSOCIATION",
    "IC": "INSURANCE COMPANY",
}
_TRADE_NAME = "ASSUMED BUSINESS NAME"
_NONPROFIT = ("NONPROFIT", "NOT-FOR-PROFIT")
_TYPE_WORDS: dict[CompanyType, tuple[str, ...]] = {
    "llc": ("LIMITED LIABILITY COMPANY",),
    "corporation": ("CORPORATION",),
    "nonprofit": _NONPROFIT,
    "partnership": ("PARTNERSHIP",),
    "trade_name": (_TRADE_NAME,),
}
_CO_ACTIVE = ("Good Standing", "Exists", "Noncompliant")
_CO_DELINQUENT = ("Delinquent",)
_CO_NEITHER = ("Effectiveness Prevented", "Registered Agent Resigned")
# The trade names give the status of the owner as a code. An empty one is an owner without status.
_OWNER_STATUS = {
    "GOOD": "Good Standing",
    "EXST": "Exists",
    **dict.fromkeys(("RP_NC", "AG_NC", "BT_NC"), "Noncompliant"),
    **dict.fromkeys(("DQ", "DQQ"), "Delinquent"),
    **dict.fromkeys(("VDISS", "DISS3Y"), "Voluntarily Dissolved"),
    "ADISS": "Administratively Dissolved",
    "CONV": "Converted",
    "MRGD": "Merged",
    "WTDR": "Withdrawn",
    "RARS": "Registered Agent Resigned",
}
# Papers in the Colorado history that carry the name of something other than the company.
_CO_OTHER_NAMES = ("Merger", "Trade Name", "Trademark", "Assumed", "Reserv")
# Colorado adds the end of a company to its name, as in SMITH LLC, Dissolved October 2, 2025.
_CO_ENDING = re.compile(
    r"^(.+?),? (Dissolved|Delinquent|Withdrawn|Colorado Authority (?:Relinquished|Terminated)) "
    r"([A-Z][a-z]+ \d{1,2}, \d{4})$"
)
_NY_ROLES: dict[str, Role] = {"1": "mail_contact", "2": "agent", "3": "principal"}
_OR_ROLES: dict[str, Role] = {"REGISTERED AGENT": "agent", "MAILING ADDRESS": "mail_contact"}
_OR_PLACES = ("PRINCIPAL PLACE OF BUSINESS", "MAILING ADDRESS", "RECORDS OFFICE")
_CHIEF = "CHIEF EXECUTIVE OFFICER"

_MAYBE_HOME = "This party is a person. The address may be a home."
_MAYBE_PERSON = "This may be a person. The address may then be a home."
_SAME_ADDRESS = "A person named here gives the same address. It may be a home."
_LEGAL_MAIL = (
    "New York sends legal papers for the company here. It can be the company, its lawyer, a "
    "filing service or a home."
)
_FILER = (
    "This is who sent the newest filing. It can be the owner, a lawyer or a filing service. The "
    "address may be a home."
)
_PAST_ROLE = "The newest filing for this role names someone else."
_ALSO_NAMED = (
    "The newest filing names this person too. The register shows someone else as chief executive."
)
_OFFICE_ELSEWHERE = (
    "This company fits by its address for legal papers. Its last known office is elsewhere."
)
_LOADED = (
    "updated_at of a record is the day on which the state last changed the whole table, not the "
    "day of its row."
)
_NO_OWNERS_YET = (
    "Oregon names new owners in one list for each month, and the posted lists do not hold this "
    "business. A list comes out a few weeks after its month ends, and a month can be missing."
)
_TX_MAIL = "This is the address for tax mail. It can be the office, an accountant or a home."
_TX_LOST = (
    "The company lost its right to do business in Texas, most often for a missed tax report or "
    "payment. It can get the right back."
)
_PA_LISTED = (
    "The state has no end for this registration. It says that many such businesses no longer "
    "operate."
)
_DELINQUENT = "The company missed a yearly report. Many such companies no longer trade."

_PEOPLE = "some lists that name people"
_SAME = 1  # The same name, or one that differs only in its ending.

_GAPS: dict[StateCode, str] = {
    "NY": (
        "New York publishes no industry, website, phone or email. An LLC names no members or "
        "managers. A corporation names only its chief executive, and only after its first two-year "
        "statement. Many companies give no office, only an address for legal papers. Offices were "
        "last published in 2021, so one can be old. An assumed name is published without the "
        "company behind it. The filing addresses skip many companies registered from July 2021 to "
        "January 2023, so a name at one that has closed can be missing."
    ),
    "OR": (
        "Oregon publishes active businesses only, so a closed one is missing. It names members, "
        "managers and officers only for nonprofits and for businesses registered in about the "
        "last year. Those lists come out a few weeks after the month of registration, and a month "
        "can be missing. It publishes no industry, website, phone or email."
    ),
    "CO": (
        "Colorado names only the registered agent of a company, not its owners or officers. For a "
        "trade name it names the owner. It publishes no county, industry, website, phone or "
        "email. Some companies from other states are only marked as other, so a search by kind "
        "misses them."
    ),
    "TX": (
        "The Texas list is the Comptroller's list of companies set up for franchise tax. It is not "
        "the register of the Secretary of State. Sole owners, most general partnerships and "
        "companies that ended their tax account are missing. It names no owner, officer or "
        "registered agent, and no website, phone or email. The address is the one for tax mail. "
        "The industry code is given for about one company in five. Active means that the "
        "Comptroller lets the company do business. That is the usual proof of good standing for "
        "tax in Texas."
    ),
    "IA": (
        "Iowa publishes active companies only, so a closed one is missing. It names only the "
        "registered agent, not owners or officers. It publishes no county, industry, website, "
        "phone or email. Sole owners and general partnerships do not have to register. The start "
        "date is the one on which the registration took effect."
    ),
    "PA": (
        "Pennsylvania publishes registered businesses only, so one that ended is missing, and it "
        "does not say whether a business is in good standing or still trades. Fictitious names, "
        "registered agents, industry, website, phone and email are missing. Officers and governors "
        "are named for about three rows in four, without the date on which they were named."
    ),
}


# Options


def _state_code(value: Any) -> Any:
    text = str(value).strip().upper()
    return next((code for code, name in _NAMES.items() if text == name.upper()), text)


State = Annotated[StateCode, BeforeValidator(_state_code)]
_STATES = Field(
    default=None,
    description=(
        "State register to search, NY, OR, CO, TX, IA or PA, or a list. Leave it out for all six."
    ),
)
_LIMIT = Field(default=20, ge=1, le=100, description="Rows to return.")
_OFFSET = Field(default=0, ge=0, le=_MAX_OFFSET, description="Rows to skip, for paging.")


def _some_letters(value: str | None) -> str | None:
    if value is not None and not _words(value):
        raise ValueError("Use at least one letter or number of the name")
    return value


def _some_city(value: str | None) -> str | None:
    if value is not None and not re.search(r"[A-Za-z]", value):
        raise ValueError("Use the name of a city or county, not a number")
    return value


class CompanySearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: State | Annotated[list[State], Field(min_length=1, max_length=6)] | None = _STATES
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the company name. Any order works. Former names are searched too in New "
            "York and Colorado, and trade names in Oregon and Colorado."
        ),
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="City of the company, such as Brooklyn or Denver. For Manhattan use New York.",
    )
    county: str | None = Field(
        default=None,
        min_length=3,
        max_length=40,
        description="County, such as Kings, Multnomah or Harris. Colorado and Iowa publish none.",
    )
    zip_code: str | None = Field(
        default=None, pattern=r"^\d{5}$", description="ZIP code of the company."
    )
    street: str | None = Field(
        default=None,
        min_length=4,
        max_length=120,
        description=(
            "House number and street, such as 350 Fifth Avenue. Finds every company that gives it "
            "as its own address, its mailing address or the address of its agent. Text after a "
            "comma is left out, so put the city and ZIP code in their own fields."
        ),
    )
    registered_from: date | None = Field(
        default=None, description="Formed or registered in the state on or after this date."
    )
    registered_to: date | None = Field(
        default=None, description="Formed or registered in the state on or before this date."
    )
    business_type: (
        CompanyType | Annotated[list[CompanyType], Field(min_length=1, max_length=5)] | None
    ) = Field(
        default=None,
        description=(
            "Kind of company, or a list of kinds. trade_name finds doing-business-as names, which "
            "include many sole owners. They are left out unless you ask for them here or search "
            "by name or street."
        ),
    )
    formed_in: Literal["same_state", "elsewhere"] | None = Field(
        default=None,
        description=(
            "elsewhere finds companies from other states and countries that registered to do "
            "business in this state."
        ),
    )
    status: Literal["active", "delinquent", "closed", "any"] = Field(
        default="active",
        description=(
            "delinquent finds Colorado companies that missed a report and Texas ones that lost the "
            "right to do business. closed covers dissolved, "
            "withdrawn, merged and inactive companies. New York needs a name for closed or any. "
            "Oregon, Iowa and Pennsylvania have active ones only. When no active company has the "
            "name you give, the others are searched too. A Colorado trade name goes by the status "
            "of its owner."
        ),
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    _letters = field_validator("name")(_some_letters)
    _places = field_validator("city", "county")(_some_city)

    @field_validator("street")
    @classmethod
    def check_street(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.split(",")[0].strip()
        words = _street_words(value)
        if (
            len(words) < 2
            or not re.fullmatch(r"\d+[A-Z]?", words[0])
            or not _street_searches(value)[1][0]
        ):
            raise ValueError("Start with the house number, then the street name")
        return value

    @model_validator(mode="after")
    def check_dates(self) -> CompanySearch:
        first, last = self.registered_from, self.registered_to
        if first and last and first > last:
            raise ValueError("registered_from is after registered_to")
        return self


class CompanyGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: State = Field(description="State register that holds the company, NY, OR, CO, TX or IA.")
    business_id: str = Field(
        pattern=r"^\d{1,12}$", description="The business_id that companies.search returns."
    )
    filing_limit: int = Field(
        default=25, ge=0, le=500, description="How many filings to return, newest first."
    )


class PeopleSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str = Field(
        min_length=2,
        max_length=120,
        description=(
            "First and last name of a person without the middle name, or the name of a firm such "
            "as a law office or a parent company."
        ),
    )
    state: State | Annotated[list[State], Field(min_length=1, max_length=6)] | None = _STATES
    role: Literal["principal", "agent", "mail_contact", "any"] = Field(
        default="any",
        description=(
            "principal covers chief executives, members, managers, officers and owners of trade "
            "names. agent covers registered agents. mail_contact covers who receives mail or "
            "legal papers for a company."
        ),
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="City in the address of the person or firm.",
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    _letters = field_validator("name")(_some_letters)
    _places = field_validator("city")(_some_city)


def _states(value: StateCode | list[StateCode] | None) -> list[StateCode]:
    asked = [value] if isinstance(value, str) else value or [*_NAMES]
    return [code for code in _NAMES if code in asked]


# Places

_SHORT_STREET = {
    **dict(zip("NORTH SOUTH EAST WEST".split(), "NSEW", strict=True)),
    **{"NORTHEAST": "NE", "NORTHWEST": "NW", "SOUTHEAST": "SE", "SOUTHWEST": "SW"},
    **{"AVENUE": "AVE", "AV": "AVE", "STREET": "ST", "ROAD": "RD", "BOULEVARD": "BLVD"},
    **{"DRIVE": "DR", "LANE": "LN", "COURT": "CT", "PLACE": "PL", "PARKWAY": "PKWY"},
    **{"HIGHWAY": "HWY", "SQUARE": "SQ", "TERRACE": "TER", "CIRCLE": "CIR", "SUITE": "STE"},
    **{
        "SAINT": "ST",
        "MOUNT": "MT",
        "FORT": "FT",
        "FLOOR": "FL",
        "APARTMENT": "APT",
        "TURNPIKE": "TPKE",
        "PLAZA": "PLZ",
    },
    **{"FIRST": "1ST", "SECOND": "2ND", "THIRD": "3RD", "FOURTH": "4TH", "FIFTH": "5TH"},
    **{"SIXTH": "6TH", "SEVENTH": "7TH", "EIGHTH": "8TH", "NINTH": "9TH", "TENTH": "10TH"},
    **{"ONE": "1", "TWO": "2", "THREE": "3", "FOUR": "4", "FIVE": "5", "SIX": "6"},
    **{"SEVEN": "7", "EIGHT": "8", "NINE": "9", "TEN": "10", "CENTER": "CTR", "CENTRE": "CTR"},
}
_DIRECTIONS = ("N", "S", "E", "W", "NE", "NW", "SE", "SW")
_LONG_CITY = {"N": "NORTH", "S": "SOUTH", "E": "EAST", "W": "WEST", "ST": "SAINT", "MT": "MOUNT"}
_LONG_CITY["FT"] = "FORT"
_SHORT_CITY = {long: short for short, long in _LONG_CITY.items()}
_CITY_ALIASES = {"NYC": "NEWYORK", "NEWYORKCITY": "NEWYORK", "MANHATTAN": "NEWYORK"}
_COUNTY_ALIASES = {"BROOKLYN": "KINGS", "MANHATTAN": "NEWYORK", "STATENISLAND": "RICHMOND"}


def _street_words(text: str) -> list[str]:
    words = re.findall(r"[A-Z0-9]+", re.sub(r"['.\u2019]", "", _fold(text)))
    return [_SHORT_STREET.get(word, word) for word in words]


def _street_searches(street: str) -> tuple[str, list[str]]:
    """A house number such as 87-50, which the word index cannot find, and what to ask the index.

    Words with many spellings, such as N, ST and AVE, are left out. For 5TH and FIFTH, and for 1
    and ONE, both are asked.
    """
    house = re.match(r"\d+-\d+", street)
    choices = []
    for word in _street_words(street[house.end() :] if house else street):
        forms = [word, *(long for long, short in _SHORT_STREET.items() if short == word)]
        if len(forms) == 1 or word[0].isdigit():
            choices.append(forms)
    return house[0] if house else "", [" ".join(words) for words in product(*choices[:6])]


def _on_street(text: str, street: str) -> bool:
    """Whether an address has this street. N, S, E or W may be there where none was typed."""
    words = _street_words(street)
    first = 2 if re.match(r"\d+-\d+", street) else 1
    side = "" if words[first] in _DIRECTIONS else f"(?:(?:{'|'.join(_DIRECTIONS)}) )?"
    wanted = rf"\b{' '.join(words[:first])} {side}{' '.join(words[first:])}\b"
    return bool(re.search(wanted, " ".join(_street_words(text))))


def _squeezed(text: str) -> str:
    return re.sub(r"[^A-Z]", "", _fold(text))


def _place_forms(place: str) -> set[str]:
    """Spellings of a place without spaces, so Saint Paul, St. Paul and ST PAUL are the same.

    THE is optional, as in The Bronx and The Dalles.
    """
    place = _fold(place)
    tail = re.search(r"[.,\s]+([A-Z]{2})$", place)
    alone = place[: tail.start()] if tail and tail[1] in US_STATES.values() else place
    words = re.findall(r"[A-Z]+", alone) or re.findall(r"[A-Z]+", place)
    first, *rest = words[1:] if words[0] == "THE" and words[1:] else words
    forms = (
        {first, _LONG_CITY.get(first, first), _SHORT_CITY.get(first, first)} if rest else {first}
    )
    names = {"".join((form, *rest)) for form in forms}
    return names | {f"THE{name}" for name in names}


def _city_forms(city: str) -> set[str]:
    names = _place_forms(city)
    names |= {_CITY_ALIASES[name] for name in names if name in _CITY_ALIASES}
    return names | {alias for alias, name in _CITY_ALIASES.items() if name in names}


def _county_forms(county: str) -> set[str]:
    names = _place_forms(re.sub(r"(?i)^\s*county of\s+|\s+county\b.*$", "", county) or county)
    return {_COUNTY_ALIASES.get(name, name) for name in names}


def _in_city(published: str, forms: set[str]) -> bool:
    return _squeezed(published) in forms


def _is_type(text: str, kind: CompanyType) -> bool:
    if kind == "corporation" and any(word in text for word in _NONPROFIT):
        return False
    return any(word in text for word in _TYPE_WORDS[kind])


def _type_sql(column: str, kind: CompanyType) -> str:
    found = _any(f"{column} like '%{word}%'" for word in _TYPE_WORDS[kind])
    if kind == "corporation":
        return f"({found} and not {_type_sql(column, 'nonprofit')})"
    return found


def _any(conditions: Iterable[str]) -> str:
    return f"({' or '.join(conditions)})"


def _where(conditions: Sequence[str]) -> str:
    return f" where {' and '.join(conditions)}" if conditions else ""


def _name_sql(column: str, wanted: _Wanted, *, marks: bool = True) -> str:
    """Every name that can hold these words. It finds too many, and ``_Wanted.rank`` drops those.

    Taking the marks out of millions of names is slow. So each word first only needs its letters in
    the right order, and only the longest word is then looked for without the marks.
    """
    words = sorted(set(wanted.words), key=lambda word: (-len(word), word))
    # BROS has other letters than BROTHERS, so each spelling is asked for.
    forms = [[word] if wanted.person else _spelled(word) for word in words]
    out = [_either(f"upper({column}) like '%{'%'.join(form)}%'" for form in some) for some in forms]
    if marks and words[0] not in ("ST", "MT", "FT"):  # Also written SAINT, MOUNT and FORT.
        out.append(_either(f"{_letters(column)} like '%{form}%'" for form in forms[0]))
    return " and ".join(out)


def _either(conditions: Iterable[str]) -> str:
    found = [*conditions]
    return found[0] if len(found) == 1 else _any(found)


def _joined_sql(columns: Iterable[str]) -> str:
    return "||' '||".join(f"coalesce({column},'')" for column in columns)


# Published values

_NO_COUNTRY = ("", "US", "USA", "UM", "OT", "YYY")
_COUNTRIES = {
    code: name.strip()
    for line in (
        "AE ARE United Arab Emirates,AR ARG Argentina,AT AUT Austria,AU AUS Australia,"
        "BE BEL Belgium,BM BMU Bermuda,BR BRA Brazil,BS BHS Bahamas,BZ BLZ Belize,CA CAN Canada,"
        "CH CHE Switzerland,CN CHN China,CY CYP Cyprus,DE DEU Germany,DK DNK Denmark,"
        "ES ESP Spain,FI FIN Finland,FR FRA France,GB GBR United Kingdom,GR GRC Greece,"
        "HK HKG Hong Kong,HU HUN Hungary,IE IRL Ireland,IL ISR Israel,IN IND India,IT ITA Italy,"
        "JP JPN Japan,KR KOR South Korea,KY CYM Cayman Islands,LU LUX Luxembourg,"
        "LV LVA Latvia,MT MLT Malta,MX MEX Mexico,MY MYS Malaysia,NL NLD Netherlands,"
        "NO NOR Norway,NZ NZL New Zealand,PA PAN Panama,PH PHL Philippines,PK PAK Pakistan,"
        "PL POL Poland,PR PRI Puerto Rico,PT PRT Portugal,RU RUS Russia,SE SWE Sweden,"
        "SG SGP Singapore,TC TCA Turks and Caicos Islands,TR TUR Turkey,TW TWN Taiwan,"
        "UA UKR Ukraine,VG VGB British Virgin Islands,VI VIR US Virgin Islands,VN VNM Vietnam,"
        "ZA ZAF South Africa"
    ).split(",")
    for code, name in ((line[:2], line[6:]), (line[3:6], line[6:]))
}


def _text(row: Row, column: str) -> str:
    """Tidy text. A date loses its time."""
    value = row.get(column)
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text[:10] if re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+", text) else text


def _filled(facts: Facts) -> Facts:
    return {name: value for name, value in facts.items() if value not in (None, "", [])}


def _zip(text: str) -> str:
    return f"{text[:5]}-{text[5:]}" if re.fullmatch(r"\d{9}", text) else text


def _country(row: Row, block: Sequence[str]) -> str:
    """The country of an address outside the United States, by name where the code is common."""
    code = _text(row, block[5]) if len(block) > 5 else ""
    # CO next to the state CO is Colorado, not Colombia.
    if code in _NO_COUNTRY or code == _text(row, block[3]):
        return ""
    return _COUNTRIES.get(code, code)


def _address(row: Row, block: Sequence[str], *, not_line: str = "") -> str:
    """One address line. ``not_line`` is a name that the table repeats in place of the street."""
    *street, city, state, zip_code = (_text(row, column) for column in block[:5])
    if not_line and street[0] == not_line:
        street[0] = ""
    state = US_STATES.get(state.lower(), state)
    place = (city, state, _zip(zip_code)) if city else ()
    country = _country(row, block) if city or any(street) else ""
    return ", ".join(filter(None, (*street, *place, country)))


def _spot(row: Row, *blocks: Sequence[str]) -> Facts:
    """City, state, ZIP code and foreign country of the first address that has a city."""
    block = next((block for block in blocks if block and _text(row, block[2])), None)
    if block is None:
        return {}
    city, state, zip_code = (_text(row, column) for column in block[2:5])
    return {
        "city": city,
        "state": state,
        "zip_code": _zip(zip_code),
        "country": _country(row, block),
    }


def _iso(text: str) -> str:
    """An ISO date from 10/23/2026 or October 23, 2026."""
    for form in ("%m/%d/%Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text, form).date().isoformat()
        except ValueError:
            continue
    return text


def _place(text: str) -> str:
    """The name of a state from its code. The registers write DE, Delaware and DELAWARE."""
    code = US_STATES.get(text.lower(), text.upper())
    return next((name.title() for name, one in US_STATES.items() if one == code), text)


def _party(
    name: str, designation: str, address: str, *, person: bool | None = None, **more: JsonValue
) -> Facts:
    """A person or a firm in a published role. ``person`` is None where the state does not say."""
    name = re.sub(r"^(C/O|%)\s*", "", name, flags=re.IGNORECASE)
    if person is None and _LEGAL_ENDING.search(" ".join(_words(name))):
        person = False
    label = None if person is False else _MAYBE_HOME if person else _MAYBE_PERSON
    kind = None if person is None else "person" if person else "organization"
    return _filled(
        {
            "name": name,
            "party_type": kind,
            "designation": designation,
            "address": address,
            "address_label": label if address else None,
            **more,
        }
    )


def _name_key(name: JsonValue) -> str:
    return " ".join(word for word in _words(str(name or "")) if len(word) > 1)


def _once(parties: Iterable[Facts]) -> list[JsonValue]:
    """Drop repeats of one name in one role. New York lists a chief executive several times."""
    out: dict[tuple[str, JsonValue], Facts] = {}
    for party in parties:
        if party.get("name"):
            out.setdefault((_name_key(party["name"]), party.get("designation")), party)
    return [*out.values()]


def _by(rows: Iterable[Row], column: str) -> dict[str, list[Row]]:
    out: dict[str, list[Row]] = {}
    for row in rows:
        out.setdefault(_text(row, column), []).append(row)
    return out


def _parties(facts: Facts, *fields: str) -> list[Facts]:
    return [as_object(one) for name in fields for one in as_list(facts.get(name, []))]


def _company(facts: Facts) -> Facts:
    """Finish a record. An address that a named person also gives may be a home."""
    homes = [
        _street_words(str(party["address"]))
        for party in _parties(facts, "principals", "agents")
        if party.get("party_type") != "organization" and party.get("address")
    ]
    for place in ("address", "mailing_address"):
        if _street_words(str(facts.get(place) or "")) in homes and not facts.get(f"{place}_label"):
            facts[f"{place}_label"] = _SAME_ADDRESS
    return _filled(facts)


def _page_url(state: StateCode, dataset: str) -> str:
    return IOWA_PAGE if state == "IA" else f"https://{_HOSTS[state]}/d/{dataset}"


def _record_url(state: StateCode, dataset: str, column: str, value: str) -> str:
    """A link that opens the published rows behind one record."""
    return f"https://{_HOSTS[state]}/resource/{dataset}.json?{column}={value}"


def _newest(rows: Iterable[Row], kind: str) -> list[Row]:
    """The addresses of one kind in the newest New York filing that has any."""
    mine = [row for row in rows if _text(row, "addr_type") == kind]
    last = max((_filed(row) for row in mine), default=None)
    return [row for row in mine if _filed(row) == last]


def _filed(row: Row) -> tuple[str, str]:
    return _text(row, "date_filed"), _text(row, "film_num")


_NY_FILER = tuple(
    f"filer_{part}" for part in ("addr1", "addr2", "city", "state", "zip5", "country")
)
_NY_PLACE = ("addr1", "addr2", "city", "state", "zip5", "country")


def _ny_listed(row: Row) -> dict[Role, Facts]:
    """The three names in the active table. It repeats a chief executive in place of the street."""
    chief = _text(row, "chairman_name")
    return {
        "principal": _chief(chief, _address(row, _block("chairman_"), not_line=chief)),
        "agent": _party(
            _text(row, "registered_agent_name"), "", _address(row, _block("registered_agent_"))
        ),
        "mail_contact": _party(_text(row, "dos_process_name"), "", _address(row, ACTIVE.mailing)),
    }


def _chief(name: str, address: str, **more: JsonValue) -> Facts:
    person = not _LEGAL_ENDING.search(" ".join(_words(name)))
    return _party(name, _CHIEF, address, person=person, **more)


def _new_york(
    number: str,
    active: Row | None,
    places: Sequence[Row],
    recent: Sequence[Row],
    papers: Sequence[Row],
    statuses: Sequence[Row],
) -> Facts:
    """A New York company from the active table, or from its filings when it is closed."""
    papers = sorted(papers, key=_filed)
    newest: Row = papers[-1] if papers else {}
    row: Row = active or {}
    past = sorted((one for one in statuses if _text(one, "status")), key=_filed)
    status = _text(past[-1], "status") if past else ""
    since = ""
    for one in reversed(past):
        if _text(one, "status") != status:
            break
        since = _text(one, "date_filed")
    # A company from elsewhere whose name is taken in New York uses a fictitious name there.
    legal, used = _text(newest, "corp_name"), _text(newest, "fict_name")
    name = _text(row, "current_entity_name") or used or legal
    offices, mails = _newest(places, "4"), _newest(places, "1")
    own_office = _address(row, ACTIVE.address)
    mail_row, mail_block = (row, ACTIVE.mailing) if active or not mails else (mails[0], _NY_PLACE)
    mail_name = _text(mail_row, "dos_process_name" if active else "name")
    chiefs = [
        _chief(_text(one, "name"), _address(one, _NY_PLACE), last_reported=_text(one, "date_filed"))
        for one in _newest(places, "3")
    ]
    if now := _name_key(_text(row, "chairman_name")):
        if now not in {_name_key(chief.get("name")) for chief in chiefs}:
            chiefs.append(_ny_listed(row)["principal"])
        chiefs.sort(key=lambda chief: _name_key(chief.get("name")) != now)
        for chief in chiefs:
            if _name_key(chief.get("name")) != now:
                chief["role_label"] = _ALSO_NAMED
    if active:
        agents = [_ny_listed(row)["agent"]]
    else:
        agents = [
            _party(_text(one, "name"), "", _address(one, _NY_PLACE)) for one in _newest(places, "2")
        ]
    filer = max(recent, key=lambda one: _text(one, "filing_date"), default={})
    if offices and not own_office:
        spot = _spot(offices[0], _NY_PLACE)
    else:
        spot = _spot(row, ACTIVE.address, ACTIVE.mailing) or _spot(mail_row, mail_block)
    return _company(
        {
            "register_state": "NY",
            "business_id": number,
            "name": name,
            "legal_name": legal if used and _words(legal) != _words(name) else None,
            "status": "Active" if active else status,
            "status_since": None if active else _iso(_text(newest, "dis_eff_date")) or since,
            "registered": _text(row, "initial_dos_filing_date")
            or (_text(papers[0], "date_filed") if papers else None),
            "business_type": _text(row, "entity_type") or _text(newest, "entitytype"),
            "formation_place": _place(_text(row, "jurisdiction") or _text(newest, "juris")),
            "county": _text(row, "county") or _text(newest, "cnty_prin_ofc"),
            "office_name": _text(row, "location_name"),
            "address": own_office or (_address(offices[0], _NY_PLACE) if offices else ""),
            "address_reported": _text(offices[0], "date_filed") if offices else None,
            "address_label": None,
            **spot,
            "mailing_name": re.sub(r"^(C/O|%)\s*", "", mail_name, flags=re.IGNORECASE),
            "mailing_address": _address(mail_row, mail_block),
            "mailing_address_label": _LEGAL_MAIL,
            "principals": _once(chiefs),
            "agents": _once(agents),
            "newest_filing": _filled(
                {
                    "document": _text(filer, "filing_type"),
                    "filed": _text(filer, "filing_date"),
                    "filed_by": _text(filer, "filer_name"),
                    "filer_address": _address(filer, _NY_FILER),
                    "filer_label": _FILER if _text(filer, "filer_name") else None,
                }
            )
            or None,
            "record_url": _record_url("NY", ACTIVE.dataset, "dos_id", number)
            if active
            else _record_url("NY", NY_FILINGS, "corpid_num", number),
        }
    )


def _or_day(row: Row) -> date | None:
    """The day a company registered, or nothing where Oregon gives none."""
    try:
        return date.fromisoformat(_text(row, "registry_date"))
    except ValueError:
        return None


def _or_name(row: Row) -> tuple[str, bool]:
    """The name in an Oregon row and whether it is a person."""
    person = " ".join(
        filter(None, (_text(row, f"{p}name") for p in ("first_", "middle_", "last_")))
    )
    if person:
        return f"{person} {_text(row, 'suffix')}".strip(), True
    return _text(row, "entity_of_record_name") or _text(row, "not_of_record_entity"), False


def _or_row(row: Row) -> Row:
    """The lists of new businesses and nonprofits name two address columns in their own way."""
    return {"address": row.get("address_"), "zip": row.get("zip_code"), **row}


def _or_party(row: Row) -> Facts:
    name, person = _or_name(row)
    kind = _text(row, "associated_name_type")
    return _party(
        name,
        "" if kind in _OR_ROLES else kind,
        _address(row, BUSINESSES.address),
        person=person,
        party_business_id=_text(row, "entity_of_record_reg_number"),
    )


def _oregon(number: str, rows: Sequence[Row], extra: Sequence[Row], county: Row) -> Facts:
    kinds = _by(rows, "associated_name_type")
    more = _by(extra, "associated_name_type")
    first = rows[0]
    day = _or_day(first)
    recent = day is not None and (datetime.now(UTC).date() - day).days < _OR_LISTED_DAYS
    office, mail, records = ((kinds.get(kind) or more.get(kind) or [{}])[0] for kind in _OR_PLACES)
    named = [row for kind in {**kinds, **more} for row in kinds.get(kind) or more[kind]]
    people = [row for row in named if _text(row, "associated_name_type") not in _OR_PLACES]
    agents = [row for row in people if _text(row, "associated_name_type") in _OR_ROLES]
    owners = _once(_or_party(row) for row in people if row not in agents)
    page = first.get("business_details")
    block = BUSINESSES.address
    return _company(
        {
            "register_state": "OR",
            "business_id": number,
            "name": _text(first, "business_name"),
            "status": "Active",
            "registered": _text(first, "registry_date"),
            "business_type": _text(first, "entity_type"),
            "nonprofit_type": next((t for row in extra if (t := _text(row, "nonprofit_type"))), ""),
            "formation_place": _place(_text(first, "jurisdiction")),
            "county": "" if "ERROR" in _text(county, "county") else _text(county, "county"),
            "renewal_due": _text(county, "anniversary_date"),
            "address": _address(office, block),
            "address_label": None,
            **_spot(office or mail, block),
            "mailing_name": _or_name(mail)[0],
            "mailing_address": _address(mail, block),
            "mailing_address_label": _MAYBE_HOME if _or_name(mail)[1] else None,
            "records_address": _or_party(records).get("address"),
            "principals": owners,
            "principals_label": _NO_OWNERS_YET if recent and not (owners or extra) else None,
            "agents": _once(map(_or_party, agents)),
            "record_url": _record_url("OR", BUSINESSES.dataset, "registry_number", number),
            "register_page": page.get("url") if isinstance(page, dict) else None,
        }
    )


def _pa_party(row: Row) -> Facts:
    """An officer, governor or organizer. The list gives no address for them."""
    parts = ("first_name", "middle_name", "last_name")
    name = " ".join(filter(None, (_text(row, part) for part in parts)))
    return _party(name, _text(row, "party_type"), "", person=bool(_text(row, "first_name")) or None)


def _pennsylvania(number: str, rows: Sequence[Row]) -> Facts:
    row = {**rows[0], "zip": re.sub(r"-0$", "", _text(rows[0], "zip"))}
    day = _text(row, "creationdate")
    return _company(
        {
            "register_state": "PA",
            "business_id": number,
            "name": _text(row, "business_name_source_") or _text(row, "business_name"),
            "status": "Active",
            "status_label": _PA_LISTED,
            "registered": None if day == _PA_NO_DAY else day,
            "business_type": _text(row, "typeofbusinessregistration"),
            "county": _text(row, "shortcountyname"),
            "address": _address(row, REGISTERED.address),
            **_spot(row, REGISTERED.address),
            "principals": _once(map(_pa_party, rows)),
            "record_url": _record_url("PA", REGISTERED.dataset, "filing_number", number),
        }
    )


def _co_name(row: Row, prefix: str, organization: str) -> tuple[str, bool]:
    parts = (_text(row, f"{prefix}{part}name") for part in ("first", "middle", "last"))
    person = " ".join(filter(None, (*parts, _text(row, f"{prefix}suffix"))))
    return (person, True) if person else (_text(row, organization), False)


def _co_agent(row: Row) -> Facts:
    name, person = _co_name(row, "agent", "agentorganizationname")
    office, mail = ENTITIES.others
    works_for = _text(row, "agentorganizationname") if person else ""
    return _party(
        name,
        "",
        _address(row, office),
        person=person,
        organization=works_for,
        mailing_address=_address(row, mail),
    )


def _co_owner(row: Row) -> Facts:
    name, person = _co_name(row, "", "registrantorganization")
    address = _address(row, TRADE_NAMES.address)
    return _party(name, "TRADE NAME OWNER", address, person=person)


def _colorado(number: str, row: Row, brands: Sequence[Row]) -> Facts:
    published = _text(row, "entityname")
    ending = _CO_ENDING.match(published)
    status, code = _text(row, "entitystatus"), _text(row, "entitytype")
    return _company(
        {
            "register_state": "CO",
            "business_id": number,
            "name": (ending[1] if ending else published) or number,
            "status": status,
            "status_label": _DELINQUENT if status in _CO_DELINQUENT else None,
            "status_since": _iso(ending[3]) if ending else None,
            "registered": _text(row, "entityformdate"),
            "business_type": _CO_TYPES.get(code),
            "business_type_code": code,
            "formation_place": _place(_text(row, "jurisdictonofformation")),
            "address": _address(row, ENTITIES.address),
            "address_label": None,
            **_spot(row, ENTITIES.address, ENTITIES.mailing),
            "mailing_address": _address(row, ENTITIES.mailing),
            "mailing_address_label": None,
            "agents": _once([_co_agent(row)]),
            "trade_names": [
                {
                    "name": _text(brand, "tradenamedescription"),
                    "registered": _text(brand, "dateadded"),
                }
                for brand in brands
            ],
            "record_url": _record_url("CO", ENTITIES.dataset, "entityid", number),
        }
    )


def _brand(number: str, row: Row) -> Facts:
    """A Colorado trade name as a business of its own, since many owners are one person."""
    return _company(
        {
            "register_state": "CO",
            "business_id": number,
            "name": _text(row, "tradenamedescription"),
            "registered": _text(row, "dateadded"),
            "effective": _text(row, "effectivedate"),
            "business_type": "TRADE NAME",
            "owner_type": _text(row, "tradenameform"),
            "owner_status": _OWNER_STATUS.get(status := _text(row, "entitystatus"), status),
            "owner_business_id": _text(row, "entityid"),
            "owner_registered": _text(row, "entityformdate"),
            "address": _address(row, TRADE_NAMES.address),
            "address_label": None,
            **_spot(row, TRADE_NAMES.address, TRADE_NAMES.mailing),
            "mailing_address": _address(row, TRADE_NAMES.mailing),
            "mailing_address_label": None,
            "principals": _once([_co_owner(row)]),
            "record_url": _record_url("CO", TRADE_NAMES.dataset, "mastertradenameid", number),
        }
    )


def _texas(number: str, rows: Sequence[Row]) -> Facts:
    """A taxpayer with a second charter has two rows. The one with the newest status counts."""
    row = max(rows, key=lambda one: (_text(one, "sos_status_date"), _text(one, "sos_charter_date")))
    right = _text(row, "right_to_transact_business_code")
    kind = _text(row, "taxpayer_organizational_type")
    county = _text(row, "taxpayer_county_code")
    at = int(county) if county.isdigit() else 0
    return _company(
        {
            "register_state": "TX",
            "business_id": number,
            "name": _text(row, "taxpayer_name"),
            "status": TEXAS_RIGHTS.get(right, right),
            "status_label": _TX_LOST if right == "N" else None,
            "charter_status": TEXAS_CHARTERS.get(charter := _text(row, "sos_status_code"), charter),
            "charter_status_since": _text(row, "sos_status_date"),
            "registered": _text(row, "sos_charter_date"),
            "franchise_tax_since": _text(row, "responsibility_beginning_date"),
            "file_number": _text(row, "secretary_of_state_sos_or_coa_file_number"),
            "business_type": TEXAS_TYPES.get(kind),
            "business_type_code": kind,
            "naics_code": _text(row, "_621111"),
            "county": TEXAS_COUNTIES[at - 1] if 0 < at <= len(TEXAS_COUNTIES) else None,
            "address": _address(row, TAXPAYERS.address),
            "address_label": _TX_MAIL,
            **_spot(row, TAXPAYERS.address),
            "record_url": _record_url("TX", TAXPAYERS.dataset, "taxpayer_number", number),
        }
    )


def _iowa(number: str, row: Row) -> Facts:
    kind = re.sub(r"^\d+ - (?:REVISED )?", "", _text(row, "corporation_type"))
    return _company(
        {
            "register_state": "IA",
            "business_id": number,
            "name": _text(row, "legal_name"),
            "status": "Active",
            "registered": _text(row, "effective_date"),
            "business_type": kind,
            "office_name": _text(row, "home_office"),
            "address": _address(row, IOWA.address),
            "address_label": None,
            **_spot(row, IOWA.address),
            "agents": _once([_iowa_agent(row)]),
            "record_url": IOWA_PAGE,
        }
    )


def _iowa_agent(row: Row) -> Facts:
    return _party(_text(row, "registered_agent"), "", _address(row, IOWA.others[0]))


def _iowa_fits(row: Row, options: CompanySearch) -> bool:
    kind, day = _iowa_kind(row), _text(row, "effective_date")
    return (
        (not options.registered_from or day >= options.registered_from.isoformat())
        and (not options.registered_to or "" < day <= options.registered_to.isoformat())
        and (not _kinds(options) or any(_is_type(kind, one) for one in _kinds(options)))
        and (not options.formed_in or ("FOREIGN" in kind) == (options.formed_in == "elsewhere"))
        and (options.street is not None or _in_place(row, IOWA.address, options))
        and (not options.street or _has_street(row, (IOWA.address, *IOWA.others), options))
    )


def _iowa_kind(row: Row) -> str:
    """The type in the words of the other states. Iowa calls a corporation only PROFIT."""
    kind = _text(row, "corporation_type")
    if "NON-PROFIT" in kind:
        return f"{kind} NONPROFIT CORPORATION"
    if re.search(r" (?:DOMESTIC|FOREIGN) (?:PROFIT|PROFESSIONAL)$", kind):
        return f"{kind} CORPORATION"
    return kind


# Reading the portals


@dataclass(slots=True)
class _Key:
    """A company that fits a search, before its record is read."""

    table: _Table
    id: str
    name: str
    day: str
    rank: int = 0
    old_name: str = ""
    facts: Facts | None = None
    ended: bool = False  # Closed or delinquent.


@dataclass(slots=True)
class _Hit:
    """A name in a published role at one company."""

    table: _Table
    company: str
    role: Role
    party: Facts
    day: str = ""
    rank: int = 0


@dataclass(slots=True)
class _Found:
    keys: list[Any] = field(default_factory=list)
    total: int | None = 0
    notes: list[str] = field(default_factory=list)
    full: bool = False
    more: bool = False  # Not counted, but a further page can hold more.
    ended: list[_Key] = field(default_factory=list)  # Left out of a search for active companies.

    def stop(self, note: str) -> None:
        """Part of the matches was not read, so there is no total."""
        self.full = True
        self.total = None
        self.notes.append(note)


def _tied(name: str) -> str:
    """The name with O BRIEN and D ANGELO as one word, so they are not read as middle initials.

    D and L can be one, so they are only tied at the start.
    """
    return re.sub(r"(?i)(\bO|^[DL])['\u2019`]?\s+(?=[a-z]{3})", r"\1", name)


def _search_forms(name: str, wanted: _Wanted) -> list[str]:
    """What to ask a word index for. It keeps O'BRIEN as two words and SAMPLE.COM as one.

    So O'BRIEN, O BRIEN and OBRIEN are each asked in both ways, and so are D'ANGELO and MC DONALD.
    """
    typed = re.findall(r"[A-Z0-9]+", re.sub(r"['\u2019]", " ", _fold(name)))
    words = [word for word in typed if word != "AND" and not _LEGAL_ENDING.fullmatch(word)]
    plain = " ".join(words or typed)
    site = re.sub(r" (COM|NET|ORG)\b", r".\1", plain)
    joined = re.sub(r"\b(O|D|L|MC) (?=[A-Z]{3})", r"\1", plain)
    split = re.compile(r"\b(O|D|L|MC)(?=[A-Z]{3})")
    spots = [found.end() for found in split.finditer(joined)][:4]
    apart = [f"{joined[:at]} {joined[at:]}" for at in spots]
    initials = re.sub(r"\b([A-Z])([A-Z])\b", r"\1 \2", plain)  # JP MORGAN and J P MORGAN.
    words = [plain, " ".join(wanted.words), site, initials, joined, split.sub(r"\1 ", joined)]
    return list(dict.fromkeys((*words, *apart, *_swapped(plain.split())[:4])))


class _Portals:
    """The portals for one call. It keeps the date of every table it reads."""

    def __init__(
        self,
        http: HttpGateway,
        token: str | None,
        iowa: Callable[[], Awaitable[IowaFile]] | None = None,
    ) -> None:
        self._http = http
        self._token = token
        self._iowa = iowa
        self.updated: dict[tuple[StateCode, str], str] = {}
        self.unread: dict[StateCode, dict[str, str]] = {}  # What a state did not send, and why.

    def miss(self, state: StateCode, what: str, error: PergamonError) -> None:
        """A part could not be read. The rows stay, and the answer says what they lack."""
        self.unread.setdefault(state, {})[what] = error.message
        note_unread(errors=[error])

    async def side(
        self, state: StateCode, what: str, call: Awaitable[dict[str, list[Row]]]
    ) -> dict[str, list[Row]]:
        """Rows of a second table. Without them the companies of the first one still stand."""
        try:
            return await call
        except PergamonError as exc:
            self.miss(state, what, exc)
            return {}

    async def each(
        self,
        state: StateCode,
        what: str,
        calls: Iterable[Awaitable[list[Row]]],
        found: _Found | None = None,
    ) -> list[list[Row]]:
        """Several reads for one answer. Those that fail are named, unless none answered."""
        replies = await asyncio.gather(*calls, return_exceptions=True)
        out: list[list[Row]] = []
        for reply in replies:
            if isinstance(reply, BaseException) and not isinstance(reply, PergamonError):
                raise reply
            out.append([] if isinstance(reply, BaseException) else reply)
        errors = [reply for reply in replies if isinstance(reply, PergamonError)]
        if errors and len(errors) == len(replies):
            raise errors[0]
        for error in errors:
            self.miss(state, what, error)
            if found:
                found.full, found.total = True, None
        return out

    async def query(self, state: StateCode, dataset: str, soql: str) -> list[Row]:
        host = _HOSTS[state]
        result = await self._http.get(
            f"https://{host}/resource/{dataset}.json",
            params={"$query": soql},
            headers={"X-App-Token": self._token} if self._token else None,
            allowed_hosts=ALLOWED_HOSTS,
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        try:
            ensure_success(result, provider=PROVIDER)
        except UpstreamRateLimited as exc:
            if self._token:
                raise
            wait = exc.headers.get("Retry-After")
            raise UpstreamRateLimited(
                f"{host} is limiting anonymous requests. Wait, or set a free Socrata app token in "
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
        rows = as_list(await asyncio.to_thread(result.json))
        try:
            changed = parsedate_to_datetime(result.header("last-modified") or "").date().isoformat()
        except ValueError:
            changed = ""
        self.updated[state, dataset] = changed
        return [as_object(row) for row in rows]

    async def of(
        self, state: StateCode, dataset: str, column: str, keys: Iterable[str]
    ) -> dict[str, list[Row]]:
        """Every row of these companies, by company number."""
        wanted = sorted(set(keys) - {""})
        if not wanted:
            return {}
        soql = f"select * where {_in(column, wanted)} order by :id limit 50000"
        found = _by(await self.query(state, dataset, soql), column)
        if not found.keys() <= {*wanted}:
            raise UpstreamError(
                f"{_NAMES[state]} sent rows without the company number that was asked for, so this "
                "is not evidence that the company does not exist"
            )
        return found

    async def iowa(self) -> IowaFile:
        if self._iowa is None:
            raise UpstreamError("This search has no reader for the Iowa list")
        listed = await self._iowa()
        self.updated["IA", IOWA.dataset] = listed.day
        return listed

    async def _in_iowa(self, options: CompanySearch) -> _Found:
        listed = await self.iowa()
        wanted = _Wanted(options.name) if options.name else None

        def fits() -> list[_Key]:
            keys = []
            for line in listed.lines:
                row = listed.row(line)
                rank = wanted.rank(row["legal_name"]) if wanted else 0
                if rank is not None and _iowa_fits(row, options):
                    day = row["effective_date"]
                    keys.append(_Key(IOWA, row["corp_number"], row["legal_name"], day, rank))
            return keys

        keys = await asyncio.to_thread(fits)
        return _Found(keys, len(keys))

    # Records

    async def load(self, table: _Table, ids: Iterable[str]) -> dict[str, Facts]:
        wanted = sorted(set(ids))
        if table is ACTIVE:
            return await self._load_new_york(wanted)
        if table is BUSINESSES:
            return await self._load_oregon(wanted)
        if table is REGISTERED:
            listed = await self.of("PA", table.dataset, table.key, wanted)
            return {key: _pennsylvania(key, found) for key, found in listed.items()}
        if table is TAXPAYERS:
            taxpayers = await self.of("TX", table.dataset, table.key, wanted)
            return {key: _texas(key, found) for key, found in taxpayers.items()}
        if table is IOWA:
            return {key: _iowa(key, row) for key, row in (await self.iowa()).get(wanted).items()}
        rows = await self.of("CO", table.dataset, table.key, wanted)
        if table is TRADE_NAMES:
            return {key: _brand(key, found[0]) for key, found in rows.items()}
        brands = await self.side(
            "CO", "trade names", self.of("CO", TRADE_NAMES.dataset, "entityid", rows)
        )
        return {key: _colorado(key, found[0], brands.get(key, [])) for key, found in rows.items()}

    async def _load_new_york(self, ids: Sequence[str], *, closed: bool = True) -> dict[str, Facts]:
        active, places, recent = await asyncio.gather(
            self.of("NY", ACTIVE.dataset, "dos_id", ids),
            self.side("NY", "addresses in filings", self.of("NY", NY_PLACES, "corpid_num", ids)),
            self.side("NY", "newest filings", self.of("NY", NY_RECENT, "dos_id", ids)),
        )
        gone = [number for number in ids if closed and number not in active]
        foreign = [
            number for number, rows in active.items() if "FOREIGN" in _text(rows[0], "entity_type")
        ]
        filings = self.of("NY", NY_FILINGS, "corpid_num", (*gone, *foreign))
        papers, statuses = await asyncio.gather(
            # Closed companies are only in the filings, so nothing stands without them.
            self.side("NY", "filings", filings) if active else filings,
            self.side(
                "NY", "status of closed companies", self.of("NY", NY_STATUS, "corpid_num", gone)
            ),
        )
        papers = {number: _own_filings(rows) for number, rows in papers.items()}
        return {
            number: _new_york(
                number,
                active.get(number, [None])[0],
                places.get(number, []),
                [row for row in recent.get(number, []) if not _is_assumed(row, "filing_type")],
                papers.get(number, []),
                statuses.get(number, []),
            )
            for number in ids
            if active.get(number) or papers.get(number)
        }

    async def _load_oregon(self, ids: Sequence[str]) -> dict[str, Facts]:
        rows, counties = await asyncio.gather(
            self.of("OR", BUSINESSES.dataset, "registry_number", ids),
            self.side("OR", "counties", self.of("OR", OR_COUNTIES, "registry_number", ids)),
        )
        today = datetime.now(UTC).date()
        lists: dict[str, list[str]] = {}
        for number, found in rows.items():
            day = _or_day(found[0])
            if day and (today - day).days < _OR_LISTED_DAYS:
                lists.setdefault(OR_MONTHS[day.month - 1], []).append(number)
            if day and (today - day).days < 70:
                lists.setdefault(OR_LAST_MONTH, []).append(number)
            if "NONPROFIT" in _text(found[0], "entity_type"):
                lists.setdefault(OR_NONPROFITS, []).append(number)
        extras = await asyncio.gather(
            *(
                self.side(
                    "OR",
                    "owners and officers",
                    self.of("OR", dataset, "registry_number", some),
                )
                for dataset, some in lists.items()
            )
        )
        return {
            number: _oregon(
                number,
                found,
                [_or_row(row) for extra in extras for row in extra.get(number, [])],
                counties.get(number, [{}])[0],
            )
            for number, found in rows.items()
        }

    # Companies that fit

    async def _conditions(self, table: _Table, options: CompanySearch) -> list[str]:
        out = []
        if options.registered_from:
            out.append(f"{table.day} >= '{options.registered_from.isoformat()}'")
        if options.registered_to:
            after = options.registered_to + timedelta(days=1)
            out.append(f"{table.day} < '{after.isoformat()}'")
            if table is REGISTERED:
                out.append(f"{table.day} >= '1800-01-01'")  # Not the date that stands for none.
        if options.city and not options.street:
            forms = sorted(_city_forms(options.city))
            out.append(_at(table, 2, lambda column: _in(_squeezed_sql(column), forms)))
        if options.zip_code and not options.street:
            out.append(_at(table, 4, lambda column: f"{column} like '{options.zip_code}%'"))
        placed = options.city or options.zip_code or options.county
        if table is BUSINESSES and placed and not options.street:
            out.append(f"associated_name_type = '{_OR_PLACES[0]}'")
        if options.county:
            out.append(await self._county(table, options.county))
        kinds = _kinds(options)
        kind_column = _PA_KIND if table is REGISTERED else "entity_type"
        if table is TAXPAYERS:
            return [*out, *_tx_conditions(kinds, options)]
        if table.state == "CO":
            if kinds and table is ENTITIES:
                codes = [
                    c for c, text in _CO_TYPES.items() if any(_is_type(text, k) for k in kinds)
                ]
                out.append(_in("entitytype", codes))
            out += _co_status(table, options.status)
        elif kinds:
            out.append(_any(_type_sql(kind_column, kind) for kind in kinds))
        elif table is not REGISTERED and _skips_trade_names(options):
            out.append(f"entity_type != '{_TRADE_NAME}'")
        if options.formed_in and table is not TRADE_NAMES:
            foreign = (
                "entitytype like 'F%'" if table is ENTITIES else f"{kind_column} like '%FOREIGN%'"
            )
            out.append(foreign if options.formed_in == "elsewhere" else f"not {foreign}")
        return out

    async def _county(self, table: _Table, county: str) -> str:
        if table is TAXPAYERS:
            forms = _county_forms(county)
            codes = [
                str(at) for at, name in enumerate(TEXAS_COUNTIES, 1) if _squeezed(name) in forms
            ]
            return f"taxpayer_county_code in ({','.join(codes or ['0'])})"
        column = "shortcountyname" if table is REGISTERED else "county"
        named = _in(_squeezed_sql(column), sorted(_county_forms(county)))
        if table in (ACTIVE, REGISTERED):
            return named
        rows = await self.query("OR", OR_COUNTIES, f"select cityzip where {named} group by cityzip")
        # Oregon derives the county from this pair, so the pair finds the same companies.
        pairs = [_text(row, "cityzip") for row in rows] or ["-"]
        return _in("upper(city)||'-'||substring(zip,1,5)", pairs)

    async def companies(self, table: _Table, options: CompanySearch) -> _Found:
        if table is IOWA:
            return await self._in_iowa(options)
        wanted = _Wanted(options.name, person=False) if options.name else None
        # A second search of Texas by name takes half a minute, so one search reads every status.
        sorts = bool(wanted) and options.status == "active" and table.dataset in _STATUS_COLUMN
        asked = options.model_copy(update={"status": "any"}) if sorts else options
        conditions = await self._conditions(table, asked)
        checked = bool(wanted or options.street)
        blocks = (table.address, table.mailing, *table.others)
        columns = [f"{table.key} as id", f"{table.name} as name", f"{table.day} as day"]
        if sorts:
            columns.append(f"{_STATUS_COLUMN[table.dataset]} as standing")
        # Companies without a date come last here too, or the pages would not fit together.
        order = f"{table.day} desc null last,{table.key} desc"
        filters = [*conditions]
        searches = [""]
        if wanted and options.name and table is REGISTERED:
            # Without the word index a name takes this table up to a minute.
            filters.append(_name_sql(table.name, wanted, marks=False))
            forms = _search_forms(options.name, wanted)[:_PA_FORMS]
            searches = [f" search {_quote(one)}" for one in forms]
        elif wanted:
            filters.append(_name_sql(table.name, wanted))
            order = f"(upper({table.name}) like '{wanted.core[0]}%') desc,{order}"
            if sorts:  # Closed companies must not push an active one out of a full answer.
                active = " and ".join(_active_sql(table))
                order = f"({active}) desc,{order}"
        if options.street:
            columns += [column for block in blocks for column in block[:5] if column]
            house, words = _street_searches(options.street)
            searches = [f" search {_quote(one)}" for one in words]
            if house:
                streets = _joined_sql(column for block in blocks for column in block[:2] if column)
                filters.append(f"{streets} like '%{house}%'")
        grouped = [table.key, table.name, table.day]
        if options.street:
            grouped += table.address
        if sorts:
            grouped.append(_STATUS_COLUMN[table.dataset])
        group = f" group by {','.join(grouped)}"
        # Each row of an Oregon business has an address of its own.
        many = table.many_rows and (table is REGISTERED or not options.street)
        rows_wanted = _MAX_ROWS + 1 if checked else options.offset + options.limit
        soql = (
            f"select {','.join(columns)}{_where(filters)}{group if many else ''} order by {order}"
        )
        count = f"count(distinct {table.key})" if table.many_rows else "count(*)"
        found = _Found()
        # A search for closed New York companies has nothing but the filings.
        only_filings = options.status == "closed" and table is ACTIVE
        read, counted, old, offices = await asyncio.gather(
            self.each(
                table.state,
                "some spellings of the name",
                (
                    self.query(table.state, table.dataset, f"{soql}{one} limit {rows_wanted}")
                    for one in searches
                ),
                found,
            ),
            _nothing()
            if checked
            else self.query(
                table.state, table.dataset, f"select {count} as total{_where(filters)}"
            ),
            self._old_names(table, options.name, wanted, found)
            if options.name and wanted
            else _nothing(),
            self._by_office(options, wanted, found)
            if table is ACTIVE and wanted and _placed(options)
            else _nothing(),
            return_exceptions=True,
        )
        if isinstance(read, BaseException):
            raise read
        if isinstance(old, BaseException) and only_filings:
            raise old
        replies = read
        counted = self._or_nothing(table, "number of matches", counted, found)
        old = self._or_nothing(table, _old_label(table), old, found)
        offices = self._or_nothing(table, "offices of older companies", offices, found)
        keys: dict[str, _Key] = {}
        for row in (row for rows in (*replies, offices) for row in rows):
            key = _new_key(table, row)
            if not key.id or (wanted and not key.name):
                raise UpstreamError(
                    f"{_NAMES[table.state]} sent a company without its number or name, so this is "
                    "not evidence that no company fits"
                )
            if wanted:
                ending = _CO_ENDING.match(key.name)
                rank = wanted.rank(ending[1] if ending else key.name)
                if rank is None:
                    continue
                key.rank = rank
            if options.street and not _has_street(row, blocks, options):
                continue
            key.ended = sorts and _has_ended(table, row)
            if keys.setdefault(key.id, key).ended and not key.ended:
                keys[key.id] = key  # A Texas taxpayer with two charters.
        if any(len(rows) > _MAX_ROWS for rows in replies) and checked:
            found.stop(
                f"More than {_MAX_ROWS:,} {_NAMES[table.state]} rows fit. Only the first "
                f"{_MAX_ROWS:,} were checked, so there is no total. Add a word or a date."
            )
        if wanted and old:
            try:
                await self._add_old_names(table, asked, conditions, wanted, old, keys, found)
            except PergamonError as exc:
                if only_filings:
                    raise
                self._or_nothing(table, _old_label(table), exc, found)
        for key in keys.values():
            (found.ended if key.ended and sorts else found.keys).append(key)
        if not found.full:
            found.total = len(found.keys) if checked else int(_text(counted[0], "total"))
        found.more = not checked and len(replies[0]) == rows_wanted
        return found

    def _or_nothing(
        self, table: _Table, what: str, reply: list[Row] | BaseException, found: _Found
    ) -> list[Row]:
        """The rows of a read that only adds to the search, or none, and then there is no total."""
        if not isinstance(reply, BaseException):
            return reply
        if not isinstance(reply, PergamonError):
            raise reply
        self.miss(table.state, what, reply)
        found.full, found.total = True, None
        return []

    async def _by_office(self, options: CompanySearch, wanted: _Wanted, found: _Found) -> list[Row]:
        """New York companies with this name whose last office is in the city or ZIP code asked.

        The active table gives few offices, so its own filter misses most of these companies.
        """
        anywhere = options.model_copy(update={"city": None, "zip_code": None})
        filters = [
            *await self._conditions(ACTIVE, anywhere),
            f"coalesce({ACTIVE.address[2]},'') = ''",
            f"{ACTIVE.day} < '{_NY_LAST_OFFICE}'",
            _name_sql(ACTIVE.name, wanted),
        ]
        most = 4 * _MAX_OFFICES
        rows = await self.query(
            "NY",
            ACTIVE.dataset,
            f"select {ACTIVE.key} as id,{ACTIVE.name} as name,{ACTIVE.day} as day"
            f"{_where(filters)} limit {most}",
        )
        fits = [
            (rank, row) for row in rows if (rank := wanted.rank(_text(row, "name"))) is not None
        ]
        nearest = [row for _, row in sorted(fits, key=lambda one: one[0])]
        if len(rows) == most or len(nearest) > _MAX_OFFICES:
            found.stop(
                f"Many New York companies have this name. Only the offices of {_MAX_OFFICES:,} "
                "were read, so some in this place can be missing. Add a word."
            )
        ids = [_text(row, "id") for row in nearest[:_MAX_OFFICES]]
        parts = await asyncio.gather(
            *(
                self.of("NY", NY_PLACES, "corpid_num", ids[start : start + 250])
                for start in range(0, len(ids), 250)
            )
        )
        places = {number: some for part in parts for number, some in part.items()}
        return [
            row
            for row in nearest
            if (offices := _newest(places.get(_text(row, "id"), []), "4"))
            and _in_place(offices[0], _NY_PLACE, options)
        ]

    async def _old_names(
        self, table: _Table, name: str, wanted: _Wanted, found: _Found
    ) -> list[Row]:
        """Names in the filing history that hold these words, current names among them."""
        columns: tuple[str, ...]
        if table is ACTIVE:
            dataset, key, columns = NY_FILINGS, "corpid_num", ("corp_name", "fict_name")
            kept = "documenttype not like '%ASSUMED NAME%'"
        elif table is ENTITIES:
            dataset, key, columns = CO_HISTORY, "entityid", ("name",)
            kept = "name is not null"
            for other in _CO_OTHER_NAMES:
                kept += f" and historydes not like '%{other}%'"
        else:
            return []
        soql = f"select {','.join((key, *columns))} where {kept} search "
        calls = (
            self.query(table.state, dataset, f"{soql}{_quote(form)} limit {_MAX_FILINGS + 1}")
            for form in _search_forms(name, wanted)
        )
        replies: list[list[Row]] = []
        try:
            async with asyncio.timeout(_FILINGS_SECONDS):
                replies = await self.each(table.state, _old_label(table), calls, found)
        except TimeoutError:
            pass
        if not replies or any(len(rows) > _MAX_FILINGS for rows in replies):
            found.stop(
                f"Too many {_NAMES[table.state]} filings hold these words, so some former names "
                "were not checked. Add a word."
            )
        pairs = {
            (_text(row, key), _text(row, column))
            for rows in replies
            for row in rows
            for column in columns
        }
        return [{"id": number, "name": old} for number, old in pairs if old]

    async def _add_old_names(
        self,
        table: _Table,
        options: CompanySearch,
        conditions: Sequence[str],
        wanted: _Wanted,
        rows: Sequence[Row],
        keys: dict[str, _Key],
        found: _Found,
    ) -> None:
        """Add companies by a former or legal name, and closed ones in New York.

        A company that is there already moves up when such a name is nearer than its current one.
        """
        ranks: dict[str, tuple[int, str]] = {}
        for row in rows:
            number, name = _text(row, "id"), _text(row, "name")
            rank = wanted.rank(name)
            if rank is not None and (rank, name) < ranks.get(number, (9, "")):
                ranks[number] = rank, name
        for number in ranks.keys() & keys.keys():
            rank, name = ranks.pop(number)
            if rank < keys[number].rank:
                keys[number].rank, keys[number].old_name = rank, name
        nearest = sorted(ranks, key=lambda number: (ranks[number][0], -int(number)))
        if len(nearest) > _MAX_OLD_NAMES:
            found.stop(
                f"{len(nearest):,} more {_NAMES[table.state]} companies have a filing with this "
                f"name. Only the nearest {_MAX_OLD_NAMES} were checked. Add a word."
            )
            nearest = nearest[:_MAX_OLD_NAMES]
        if not nearest:
            return
        more: list[_Key] = []
        if table is ACTIVE and (options.status in ("closed", "any") or _placed(options)):
            loaded = await self._load_new_york(nearest, closed=options.status != "active")
            more = [
                _Key(table, number, str(facts["name"]), str(facts.get("registered")), facts=facts)
                for number, facts in loaded.items()
                if _still_fits(facts, options)
            ]
        else:
            where = _where([*conditions, _in(table.key, nearest)])
            columns = f"{table.key} as id,{table.name} as name,{table.day} as day"
            if standing := _STATUS_COLUMN.get(table.dataset):
                columns += f",{standing} as standing"
            for row in await self.query(
                table.state, table.dataset, f"select {columns}{where} limit {_MAX_OLD_NAMES}"
            ):
                more.append(_new_key(table, row))
                more[-1].ended = _has_ended(table, row)
        for key in more:
            key.rank, name = ranks[key.id]
            ending = _CO_ENDING.match(key.name)
            if _words(name) != _words(ending[1] if ending else key.name):
                key.old_name = name
            keys[key.id] = key
        if options.status == "closed" and table is ACTIVE:
            for number in [n for n, key in keys.items() if key.facts is None]:
                del keys[number]

    # People

    async def people(self, state: StateCode, options: PeopleSearch) -> _Found:
        name = _tied(options.name)
        wanted = _Wanted(name, person=True)
        if state == "NY":
            hits, full = await self._people_new_york(name, options.role, wanted)
        elif state == "OR":
            hits, full = await self._people_oregon(wanted)
        elif state == "IA":
            hits, full = await self._people_iowa(wanted), False
        elif state == "PA":
            hits, full = await self._people_pennsylvania(name, wanted)
        else:
            hits, full = await self._people_colorado(wanted)
        found = _Found(total=None if self.unread.get(state) else 0)
        forms = _city_forms(options.city) if options.city else set()
        for hit in hits:
            rank = wanted.rank(str(hit.party.get("name") or ""))
            if rank is None or options.role not in ("any", hit.role):
                continue
            if forms and not any(
                _in_city(part, forms) for part in str(hit.party.get("address")).split(", ")
            ):
                continue
            hit.rank = rank
            found.keys.append(hit)
        if full:
            found.stop(
                f"More than {_MAX_ROWS:,} {_NAMES[state]} rows hold these words. Only "
                f"{_MAX_ROWS:,} were checked, so there is no total. Add a word."
            )
        return found

    async def _people_new_york(
        self, name: str, asked: str, wanted: _Wanted
    ) -> tuple[list[_Hit], bool]:
        """Names in the filing addresses, and in the active table for the many companies that the
        filing addresses skip."""
        kinds = [kind for kind, role in _NY_ROLES.items() if asked in ("any", role)]
        listed = _joined_sql(("dos_process_name", "registered_agent_name", "chairman_name"))
        filters = {
            NY_PLACES: f"{_in('addr_type', kinds)} and corpid_num is not null and name is not null",
            ACTIVE.dataset: _name_sql(listed, wanted),
        }
        forms = _search_forms(name, wanted)
        replies = await self.each(
            "NY",
            _PEOPLE,
            (
                self.query(
                    "NY",
                    dataset,
                    f"select * where {where} search {_quote(form)} limit {_MAX_ROWS}",
                )
                for dataset, where in filters.items()
                for form in forms
            ),
        )
        rows = sorted(
            (row for rows in replies[: len(forms)] for row in rows),
            key=lambda row: _text(row, "date_filed"),
            reverse=True,
        )
        hits = []
        if any(_text(row, "addr_type") not in _NY_ROLES for row in rows):
            raise UpstreamError(
                "New York sent people without a known role, so this is not evidence that nobody "
                "fits"
            )
        for row in rows:
            role, filed = _NY_ROLES[_text(row, "addr_type")], _text(row, "date_filed")
            party = _party(
                _text(row, "name"),
                _CHIEF if role == "principal" else "",
                _address(row, _NY_PLACE),
                last_reported=filed,
            )
            hits.append(_Hit(ACTIVE, _text(row, "corpid_num"), role, party, filed))
        hits += [
            _Hit(ACTIVE, _text(row, "dos_id"), role, party, _text(row, ACTIVE.day))
            for rows in replies[len(forms) :]
            for row in rows
            for role, party in _ny_listed(row).items()
            if party.get("name")
        ]
        return hits, any(len(rows) == _MAX_ROWS for rows in replies)

    async def _people_oregon(self, wanted: _Wanted) -> tuple[list[_Hit], bool]:
        names = _joined_sql(
            ("first_name", "last_name", "entity_of_record_name", "not_of_record_entity")
        )
        tables = (BUSINESSES.dataset, OR_NONPROFITS, OR_LAST_MONTH, *OR_MONTHS)
        replies = await self.each(
            "OR",
            _PEOPLE,
            (
                self.query(
                    "OR", table, f"select * where {_name_sql(names, wanted)} limit {_MAX_ROWS}"
                )
                for table in tables
            ),
        )
        hits = [
            _Hit(
                BUSINESSES,
                _text(row, "registry_number"),
                _OR_ROLES.get(_text(row, "associated_name_type"), "principal"),
                _or_party(_or_row(row)),
            )
            for rows in replies
            for row in rows
        ]
        return hits, any(len(rows) == _MAX_ROWS for rows in replies)

    async def _people_pennsylvania(self, name: str, wanted: _Wanted) -> tuple[list[_Hit], bool]:
        names = _joined_sql(("first_name", "middle_name", "last_name"))
        filters = _name_sql(names, wanted, marks=False)
        replies = await self.each(
            "PA",
            _PEOPLE,
            (
                self.query(
                    "PA",
                    REGISTERED.dataset,
                    f"select * where {filters} search {_quote(form)} limit {_MAX_ROWS}",
                )
                for form in _search_forms(name, wanted)[:_PA_FORMS]
            ),
        )
        hits = [
            _Hit(REGISTERED, number, "principal", _pa_party(row), _text(row, "creationdate"))
            for rows in replies
            for row in rows
            if (number := _text(row, "filing_number"))
        ]
        return hits, any(len(rows) == _MAX_ROWS for rows in replies)

    async def _people_iowa(self, wanted: _Wanted) -> list[_Hit]:
        """Registered agents only, since Iowa names nobody else."""
        listed = await self.iowa()

        def fits() -> list[_Hit]:
            rows = (listed.row(line) for line in listed.lines)
            return [
                _Hit(IOWA, row["corp_number"], "agent", _iowa_agent(row), row["effective_date"])
                for row in rows
                if wanted.rank(row["registered_agent"]) is not None
            ]

        return await asyncio.to_thread(fits)

    async def _people_colorado(self, wanted: _Wanted) -> tuple[list[_Hit], bool]:
        agent = _joined_sql(("agentfirstname", "agentlastname", "agentorganizationname"))
        owner = _joined_sql(("firstname", "lastname", "registrantorganization"))
        agents, owners = await self.each(
            "CO",
            _PEOPLE,
            (
                self.query(
                    "CO",
                    table.dataset,
                    f"select * where {_name_sql(names, wanted)} limit {_MAX_ROWS}",
                )
                for table, names in ((ENTITIES, agent), (TRADE_NAMES, owner))
            ),
        )
        hits = [_Hit(ENTITIES, _text(row, "entityid"), "agent", _co_agent(row)) for row in agents]
        hits += [
            _Hit(TRADE_NAMES, _text(row, "mastertradenameid"), "principal", _co_owner(row))
            for row in owners
        ]
        return hits, len(agents) == _MAX_ROWS or len(owners) == _MAX_ROWS


def _new_key(table: _Table, row: Row) -> _Key:
    # Oregon gives the time of day too. Keeping it puts the pages in the order of the portal.
    return _Key(table, _text(row, "id"), _text(row, "name"), str(row.get("day") or ""))


def _old_label(table: _Table) -> str:
    return "former names and closed companies" if table is ACTIVE else "former names"


async def _nothing() -> list[Row]:
    return []


def _is_assumed(row: Row, column: str) -> bool:
    return "ASSUMED NAME" in _text(row, column)


def _own_filings(rows: Iterable[Row]) -> list[Row]:
    """Filings without assumed names, whose numbers belong to other companies."""
    return [row for row in rows if not _is_assumed(row, "documenttype")]


def _kinds(options: CompanySearch) -> list[CompanyType]:
    kinds = options.business_type
    return [kinds] if isinstance(kinds, str) else kinds or []


def _skips_trade_names(options: CompanySearch) -> bool:
    return not (options.business_type or options.name or options.street)


def _squeezed_sql(column: str) -> str:
    out = f"upper({column})"
    for mark in " .,-":
        out = f"replace({out},'{mark}','')"
    return out


_TX_ACTIVE = (
    "(right_to_transact_business_code like 'A%' or right_to_transact_business_code like 'D%')"
)


def _tx_conditions(kinds: Sequence[CompanyType], options: CompanySearch) -> list[str]:
    """Filters on the codes of the Comptroller. Some codes end in a space or a line break."""
    out = []
    right = "right_to_transact_business_code"
    if options.status == "active":
        out.append(_TX_ACTIVE)
    elif options.status == "delinquent":
        out.append(f"{right} like 'N%'")
    codes = [*TEXAS_TYPES]
    if kinds:
        codes = [code for code in codes if any(_is_type(TEXAS_TYPES[code], one) for one in kinds)]
    if options.formed_in:
        away = options.formed_in == "elsewhere"
        codes = [code for code in codes if ("FOREIGN" in TEXAS_TYPES[code]) == away]
    if len(codes) < len(TEXAS_TYPES):
        out.append(_in("trim(taxpayer_organizational_type)", codes))
    return out


def _co_status(table: _Table, status: str) -> list[str]:
    """A trade name goes by the status of its owner. One without a status is open."""
    groups = {"active": _CO_ACTIVE, "delinquent": _CO_DELINQUENT}
    open_ones = (*_CO_ACTIVE, *_CO_DELINQUENT, *_CO_NEITHER)
    names = groups.get(status, open_ones)
    column = "entitystatus"
    if table is TRADE_NAMES:
        column = "coalesce(entitystatus,'')"
        empty = [""] if status != "delinquent" else []
        names = (*empty, *(code for code, text in _OWNER_STATUS.items() if text in names))
    if status == "any":
        return []
    return [f"{'not ' if status == 'closed' else ''}{_in(column, names)}"]


def _active_sql(table: _Table) -> list[str]:
    if table is TAXPAYERS:
        return [_TX_ACTIVE]
    return _co_status(table, "active")


_STATUS_COLUMN = {
    TAXPAYERS.dataset: "right_to_transact_business_code",
    ENTITIES.dataset: "entitystatus",
    TRADE_NAMES.dataset: "entitystatus",
}


def _has_ended(table: _Table, row: Row) -> bool:
    """Whether a row that was read with its status is of a closed or delinquent company."""
    status = _text(row, "standing")
    if table is TAXPAYERS:
        return status[:1] not in ("A", "D")
    if table is TRADE_NAMES:
        return bool(status) and _OWNER_STATUS.get(status) not in _CO_ACTIVE
    return table is ENTITIES and status not in _CO_ACTIVE


def _at(table: _Table, part: int, condition: Callable[[str], str]) -> str:
    """Test the office, or the mailing address of a company that gives no office."""
    if not table.mailing:
        return condition(table.address[part])
    alone = f"coalesce({table.address[2]},'') = '' and {condition(table.mailing[part])}"
    return f"({condition(table.address[part])} or ({alone}))"


def _placed(options: CompanySearch) -> bool:
    return bool((options.city or options.zip_code) and not options.street)


def _in_place(row: Row, block: Sequence[str], options: CompanySearch) -> bool:
    """Whether one address is in the city and the ZIP code that were asked."""
    return (
        not options.city or _in_city(_text(row, block[2]), _city_forms(options.city))
    ) and _text(row, block[4]).startswith(options.zip_code or "")


def _shown_in_place(facts: Facts, options: CompanySearch) -> bool:
    return _in_place(facts, ("", "", "city", "state", "zip_code"), options)


def _has_street(row: Row, blocks: Iterable[Sequence[str]], options: CompanySearch) -> bool:
    """Whether one published address has the street, and the city and ZIP code that were asked."""
    return any(
        _on_street(f"{_text(row, block[0])} {_text(row, block[1])}", options.street or "")
        and _in_place(row, block, options)
        for block in blocks
        if block
    )


def _still_fits(facts: Facts, options: CompanySearch) -> bool:
    """The filters for a New York company that was read whole."""
    kind, day = str(facts.get("business_type")), str(facts.get("registered"))
    foreign = "FOREIGN" in kind
    mail = str(facts.get("mailing_address") or "").split(", ")
    streets = [facts.get("address"), facts.get("mailing_address")]
    streets += [party.get("address") for party in _parties(facts, "principals", "agents")]
    return (
        (
            options.status == "any"
            or (facts.get("status") == "Active") == (options.status == "active")
        )
        and (not _kinds(options) or any(_is_type(kind, one) for one in _kinds(options)))
        and (not options.formed_in or foreign == (options.formed_in == "elsewhere"))
        and (not options.registered_from or day >= options.registered_from.isoformat())
        and (not options.registered_to or day <= options.registered_to.isoformat())
        and (
            _shown_in_place(facts, options)
            or (
                (not options.city or any(_in_city(p, _city_forms(options.city)) for p in mail))
                and any(part.startswith(options.zip_code or "") for part in mail[1:])
            )
        )
        and (
            not options.county
            or _squeezed(str(facts.get("county"))) in _county_forms(options.county)
        )
        and (
            not options.street
            or any(_on_street(str(one), options.street) for one in streets if one)
        )
    )


def _has_the_name(found: Sequence[_Found]) -> bool:
    return any(key.rank <= _SAME and not key.old_name for one in found for key in one.keys)


def _tables(state: StateCode, options: CompanySearch) -> tuple[list[_Table], str]:
    """The tables to search in one state, and why part of the search cannot be answered."""
    kinds = _kinds(options)
    if state == "CO":
        if options.county:
            return [], "Colorado publishes no county. Search a city or a ZIP code there."
        plain = kinds != ["trade_name"]
        if options.formed_in and not plain:
            return [], "Colorado gives no home state for a trade name. Leave out formed_in."
        brands = "trade_name" in kinds or (not kinds and not _skips_trade_names(options))
        brands = brands and not options.formed_in
        return [ENTITIES] * plain + [TRADE_NAMES] * brands, ""
    if state == "TX":
        if kinds == ["trade_name"]:
            return [], "Texas trade names are filed with each county and are not in this list."
        if options.status == "closed":
            return [], "The Texas list leaves out closed companies. Set status to delinquent there."
        return [TAXPAYERS], (
            "The Texas list leaves out closed companies." if options.status == "any" else ""
        )
    if options.status == "delinquent":
        return [], f"Only Colorado and Texas mark delinquent companies, not {_NAMES[state]}."
    if state == "IA":
        if options.county:
            return [], "Iowa publishes no county. Search a city or a ZIP code there."
        if options.status == "closed" or kinds == ["trade_name"]:
            return [], "Iowa publishes active companies only, without trade names."
        return [IOWA], "Iowa publishes active companies only." if options.status == "any" else ""
    if state == "PA":
        if options.status == "closed":
            return [], "Pennsylvania publishes registered businesses only."
        if kinds == ["trade_name"]:
            return [], "The Pennsylvania list has no fictitious names."
        return [REGISTERED], (
            "Pennsylvania publishes registered businesses only." if options.status == "any" else ""
        )
    if state == "OR":
        if options.status == "closed":
            return [], "Oregon publishes active businesses only."
        return [BUSINESSES], (
            "Oregon publishes active businesses only." if options.status == "any" else ""
        )
    if kinds == ["trade_name"]:
        return [], "New York publishes assumed names without the company behind them."
    if options.status in ("closed", "any") and not options.name:
        reason = "New York lists closed companies only by name. Add a name to find them."
        return ([ACTIVE] if options.status == "any" else []), reason
    return [ACTIVE], ""


class StateCompaniesAdapter(SourceAdapter):
    provider_id = PROVIDER

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._settings = settings
        self._token = settings.socrata_app_token
        self._memory = Memory()
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"companies.search", "companies.get", "principals.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="State Company Registers (NY, OR, CO, TX, IA, PA)",
            description=(
                "Find companies in the registers of six states, with their status, start date, "
                "address and registered agent, and the officers, members or owners that the state "
                "publishes."
            ),
            homepage=_page_url("NY", ACTIVE.dataset),
            license=(
                "Colorado marks its tables as public domain. New York and Oregon state no license "
                "on their main tables. Oregon marks its list of last month as a US government "
                "work. Texas, Iowa and Pennsylvania state none beside their lists."
            ),
            attribution=", ".join(_OFFICES.values()),
            capabilities=(
                CapabilityDescriptor(
                    id="companies.search",
                    summary=(
                        "Which companies and LLCs were newly formed in this city or county since a "
                        "date, which are active, and which share one street address?"
                    ),
                    input_model=CompanySearch,
                ),
                CapabilityDescriptor(
                    id="companies.get",
                    summary=(
                        "Is this company in good standing, who is its registered agent, and what "
                        "were its former names and filings?"
                    ),
                    input_model=CompanyGet,
                ),
                CapabilityDescriptor(
                    id="principals.search",
                    summary=(
                        "Which companies does this person or firm own, or act as registered agent "
                        "for?"
                    ),
                    input_model=PeopleSearch,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        portals = _Portals(
            self._http,
            self._token,
            lambda: load_iowa(self._http, self._settings, self._memory),
        )
        if capability_id == "companies.search" and isinstance(options, CompanySearch):
            return await self._companies(portals, options)
        if capability_id == "companies.get" and isinstance(options, CompanyGet):
            return await self._get(portals, options)
        if capability_id == "principals.search" and isinstance(options, PeopleSearch):
            return await self._people(portals, options)
        raise UpstreamError(f"{self.provider_id} has no {capability_id}")

    async def _companies(self, portals: _Portals, options: CompanySearch) -> AdapterResult:
        states = _states(options.state)
        reasons, found, failed = await self._search(portals, options, states)
        widened = ""
        if options.name and options.status == "active" and not _has_the_name(found):
            widened = await self._add_not_active(portals, options, states, reasons, found, failed)
        keys = [key for one in found for key in one.keys]
        keys.sort(key=lambda key: (key.day, key.id), reverse=True)
        keys.sort(key=lambda key: (key.rank, bool(key.old_name)))
        page = keys[options.offset : options.offset + options.limit]
        records = await self._records(portals, page)
        rows = []
        for key in page:
            if facts := key.facts or records.get((key.table.dataset, key.id)):
                elsewhere = (
                    key.table is ACTIVE and _placed(options) and not _shown_in_place(facts, options)
                )
                extra: Facts = {
                    "name_match": MATCHES[key.rank] if options.name else None,
                    "other_name_that_fits": key.old_name,
                    "place_label": _OFFICE_ELSEWHERE if elsewhere else None,
                }
                rows.append({**facts, **_filled(extra)})
        notes = [widened] if widened and rows else []
        ended = sum(len(one.ended) for one in found)
        if options.name and options.status == "active" and ended and not widened:
            notes.append(
                "Closed or delinquent companies that hold these words and are left out: "
                f"{ended:,}. Set status to any to see them."
            )
        if left := unread_note(len(page) - len(rows), len(page), context="the company tables"):
            notes.append(str(left["note"]))
        if options.name and rows:
            notes.append(
                "The nearest names come first, and the newest company among equals. name_match "
                "says how near. A name is a candidate and no proof, so check the address."
            )
        if rows and any(portals.updated.values()):
            notes.append(_LOADED)
        if _skips_trade_names(options) and {"OR", "CO"} & {*states}:
            notes.append("Trade names are left out. Set business_type to trade_name for them.")
        if "NY" in states and _placed(options):
            notes.append(
                "The main New York table gives few offices. For the rest the city and ZIP code are "
                "those of the address for legal papers, which can be a lawyer or a filing service. "
                "A row whose last known office is in another place says so in place_label."
            )
            if not options.name:
                notes.append(
                    "Older companies whose office is here but whose legal papers go elsewhere are "
                    "missing. Add a name to find them, or search by county."
                )
        if options.street:
            notes.append(f"The street searched was {options.street}.")
            if _street_words(options.street)[1] not in _DIRECTIONS:
                notes.append("Addresses with N, S, E or W before the street name are included.")
            if "NY" in states:
                notes.append(
                    "New York offices that are only in statements up to 2021 are not searched by "
                    "street."
                )
        hint = "Drop a filter or widen the dates."
        if options.name:
            hint = "Try fewer words or another spelling."
        if widened:
            hint += " Closed and delinquent companies were searched too, where a state lists them."
        elif options.status == "active":
            hint += " Only active companies were searched. Set status to any for closed ones."
        if options.county:
            hint += " Check the spelling of the county and its state."
        return self._answer(
            "companies",
            rows,
            found,
            notes,
            reasons,
            failed,
            states,
            options,
            portals,
            hint,
            [_organization(row, portals) for row in rows],
            len(page),
        )

    @staticmethod
    async def _search(
        portals: _Portals, options: CompanySearch, states: Sequence[StateCode]
    ) -> tuple[dict[StateCode, list[str]], list[_Found], dict[StateCode, str]]:
        plan = {state: _tables(state, options) for state in states}
        reasons = {state: [reason] for state, (_, reason) in plan.items() if reason}
        tables = [table for state in states for table in plan[state][0]]
        found, failed = await _every(
            [table.state for table in tables],
            [portals.companies(table, options) for table in tables],
        )
        return reasons, found, failed

    async def _add_not_active(
        self,
        portals: _Portals,
        options: CompanySearch,
        states: Sequence[StateCode],
        reasons: dict[StateCode, list[str]],
        found: list[_Found],
        failed: dict[StateCode, str],
    ) -> str:
        """Look for the name among closed and delinquent companies, so that none looks missing."""
        active = {(key.table.dataset, key.id) for one in found for key in one.keys}
        ended = [_Found(one.ended, len(one.ended)) for one in found if one.ended]
        wider = options.model_copy(update={"status": "any"})
        if "NY" in states and "NY" not in failed:  # Closed ones are in other tables there.
            try:
                _, more, missed = await self._search(portals, wider, ["NY"])
                ended += more
            except PergamonError as exc:
                missed = {"NY": exc.message}
            for reason in missed.values():
                reasons.setdefault("NY", []).append(
                    f"Closed companies in New York were not read. {reason}"
                )
        elif not {"TX", "CO"} & {*states}:
            return ""
        for state in states:
            if not active and state not in failed and (reason := _tables(state, wider)[1]):
                reasons.setdefault(state, []).append(reason)
        looser = 0
        for one in ended:
            fits = [key for key in one.keys if (key.table.dataset, key.id) not in active]
            one.keys = [key for key in fits if key.rank <= _SAME or not active]
            looser += len(fits) - len(one.keys)
            one.notes = []
            one.total = len(one.keys) if one.total is not None else None
        found += ended
        count = sum(len(one.keys) for one in ended)
        what = "has exactly this name" if active else "fits this name"
        how = "have it" if active and looser else "fit"
        told = f"{looser:,} more with a longer name are left out. Set status to any to see them. "
        return (
            f"No active company {what}, so companies of every status were searched too. {count} "
            f"that are closed or delinquent {how}. {told if looser else ''}"
            "Read status before you use a row."
        )

    async def _records(
        self, portals: _Portals, keys: Sequence[_Key] | Sequence[_Hit]
    ) -> dict[tuple[str, str], Facts]:
        wanted: dict[str, tuple[_Table, list[str]]] = {}
        for key in keys:
            if isinstance(key, _Hit) or key.facts is None:
                number = key.company if isinstance(key, _Hit) else key.id
                wanted.setdefault(key.table.dataset, (key.table, []))[1].append(number)
        loaded = await asyncio.gather(
            *(portals.load(*one) for one in wanted.values()), return_exceptions=True
        )
        held: dict[tuple[str, str], Facts] = {}
        for (dataset, (table, _)), records in zip(wanted.items(), loaded, strict=True):
            if isinstance(records, PergamonError):
                # The search has already read who fits, so those stay with what it gave.
                portals.miss(table.state, "full records", records)
                held |= {
                    (dataset, number): facts
                    for key in keys
                    if key.table is table and (facts := _brief(key))
                    for number in (str(facts["business_id"]),)
                }
            elif isinstance(records, BaseException):
                raise records
            else:
                held |= {(dataset, number): facts for number, facts in records.items()}
        return held

    async def _people(self, portals: _Portals, options: PeopleSearch) -> AdapterResult:
        states = _states(options.state)
        reasons: dict[StateCode, list[str]] = {}
        if "TX" in states:
            reasons["TX"] = ["The Texas list names no owner, officer or agent."]
        if options.role in ("principal", "mail_contact") and "IA" in states:
            reasons["IA"] = ["Iowa names only registered agents."]
        states = [state for state in states if state not in reasons]
        found, failed = await _every(states, [portals.people(state, options) for state in states])
        # One person can hold several roles in a company and be listed in several filings.
        entries: dict[tuple[str, str, str], list[_Hit]] = {}
        for one in found:
            groups: dict[tuple[str, str, str], list[_Hit]] = {}
            for hit in one.keys:
                key = hit.table.dataset, hit.company, _name_key(hit.party["name"])
                groups.setdefault(key, []).append(hit)
            one.keys = [*groups]
            if one.total is not None:
                one.total = len(groups)
            entries |= groups
        order = sorted(entries, key=lambda key: (entries[key][0].day, key[1]), reverse=True)
        order.sort(key=lambda key: (entries[key][0].rank, key[2]))
        page = [entries[key] for key in order[options.offset : options.offset + options.limit]]
        records = await self._records(portals, [hits[0] for hits in page])
        rows: list[Facts] = []
        for hits in page:
            company = records.get((hits[0].table.dataset, hits[0].company))
            # Without every filing nobody can say that a role was given to someone else.
            whole = company if hits[0].table.state not in portals.unread else None
            main, *others = ({"role": role, **party} for role, party in _roles(hits, whole))
            rows.append(_filled({**main, "other_entries": [*others], "company": company}))
        notes = [
            "Two people can share a name. Compare the addresses before you treat them as one. "
            "Check the status of each company, because closed ones are included."
        ]
        hint = "Try fewer words or the legal first name, drop the city, or set role to any."
        return self._answer(
            "people",
            rows,
            found,
            notes,
            reasons,
            failed,
            states,
            options,
            portals,
            hint,
            [_party_item(row) for row in rows],
            len(page),
        )

    def _answer(
        self,
        key: str,
        rows: Sequence[Facts],
        found: Sequence[_Found],
        notes: list[str],
        reasons: dict[StateCode, list[str]],
        failed: dict[StateCode, str],
        states: Sequence[StateCode],
        options: CompanySearch | PeopleSearch,
        portals: _Portals,
        hint: str,
        items: Sequence[Primitive],
        taken: int,
    ) -> AdapterResult:
        for state, reason in failed.items():
            reasons.setdefault(state, []).append(f"{_NAMES[state]} did not answer. {reason}")
        unread = _unread(portals)
        whole = bool(found) and not failed and all(one.total is not None for one in found)
        total = sum(one.total or 0 for one in found) if whole else None
        # Rows that could not be read are passed too, or the next page would repeat the others.
        end = options.offset + taken
        seen = sum(max(len(one.keys), one.total or 0) for one in found)
        notes = [*(note for one in found for note in one.notes), *notes]
        more = bool(rows) and (end < seen or any(one.more and one.total is None for one in found))
        if more and end > _MAX_OFFSET:
            more = False
            notes.append(f"Paging stops after {_MAX_OFFSET:,} rows. Add a filter to see the rest.")
        if not rows and found:
            what = "company" if key == "companies" else "person or firm"
            empty = f"No {what} fits this search. {hint}"
            if failed:
                empty = (
                    f"No {what} fits in the registers that answered. The others are under "
                    f"not_searched, so this is not evidence that none exists. {hint}"
                )
            elif unread:
                empty = (
                    f"No {what} fits in what could be read, so this is not evidence that none "
                    f"exists. {hint}"
                )
            notes.insert(0, "The offset is past the last match." if options.offset else empty)
        if rows and failed:
            silent = " and ".join(_NAMES[state] for state in failed)
            notes.insert(
                0,
                f"{silent} did not answer, so this is not the full list. Its rows would stand "
                "between these. Ask again before you read further pages.",
            )
        notes[:0] = unread.values()
        if not found:
            notes.insert(0, "No register can answer this. The reasons are under not_searched.")
        data: Facts = {
            key: [*rows],
            "count": len(rows),
            "total": total,
            "not_searched": {state: " ".join(why) for state, why in reasons.items()},
            **({"did_not_answer": [*failed]} if failed else {}),
            **({"not_read": {**unread}} if unread else {}),
            "missing_by_state": {state: _GAPS[state] for state in states},
            "tables_updated": {
                f"{_HOSTS[state]}/{dataset}": day
                for (state, dataset), day in portals.updated.items()
            },
            "note": " ".join((*notes, "Fields without a value are left out.")),
        }
        return AdapterResult(
            data=data,
            primitives=[*items],
            source_urls=[_page_url(*table) for table in portals.updated],
            page=Page(total=total, next_cursor=str(end) if more else None),
            cache_ttl_seconds=0 if failed or unread else _CACHE_SECONDS,
            partial=bool(failed or unread),
            attribution=_credit(portals),
        )

    async def _get(self, portals: _Portals, options: CompanyGet) -> AdapterResult:
        state, number = options.state, options.business_id
        if state == "PA" and number.isdigit():
            number = number.zfill(10)  # The state's own website leaves out the zeros.
        facts, links = None, []
        for table in _TABLES[state]:
            if facts := (await portals.load(table, [number])).get(number):
                break
        if facts is None:
            gap = _GAPS[state] if state in ("OR", "TX", "IA", "PA") else ""
            raise ResourceNotFound(
                f"The {_NAMES[state]} register has no company with ID {number}. Find the ID with "
                f"companies.search. {gap}".strip()
            )
        if state == "NY":
            papers, stock = await asyncio.gather(
                portals.side("NY", "filings", portals.of("NY", NY_FILINGS, "corpid_num", [number])),
                portals.side(
                    "NY", "authorized stock", portals.of("NY", NY_STOCK, "corpid_num", [number])
                ),
            )
            rows = sorted(_own_filings(papers.get(number, [])), key=_filed, reverse=True)
            facts["authorized_stock"] = _shares(stock.get(number, []))
            filings = [_ny_filing(row) for row in rows]
            names = [_text(row, column) for row in rows for column in ("corp_name", "fict_name")]
            links = [NY_FILINGS]
        elif state == "CO":
            history = await portals.side(
                "CO", "filings", portals.of("CO", CO_HISTORY, "entityid", [number])
            )
            rows = sorted(
                history.get(number, []), key=lambda row: _text(row, "receiveddate"), reverse=True
            )
            filings = [_co_filing(row) for row in rows]
            names = [
                _text(row, "name")
                for row in rows
                if not any(other in _text(row, "historydes") for other in _CO_OTHER_NAMES)
            ]
            facts["merged_companies"] = [
                filing
                for row, filing in zip(rows, filings, strict=True)
                if "Merger" in _text(row, "historydes")
                and _words(_text(row, "name")) not in ([], _words(str(facts["name"])))
            ]
            links = [CO_HISTORY]
        else:
            filings, names = [], []
        current = {" ".join(_words(str(facts.get(key) or ""))) for key in ("name", "legal_name")}
        current.add("")
        former = {" ".join(_words(name)): name for name in reversed(names)}
        facts["former_names"] = [name for key, name in former.items() if key not in current]
        facts["filings"] = [*filings[: options.filing_limit]]
        unread = _unread(portals)
        missed = "filings" in portals.unread.get(state, {})
        facts["filing_count"] = len(filings) if links and not missed else None
        note = "" if facts.get("principals") else "The state names no officer or owner here. "
        if facts.get("principals_label"):
            note = f"{_NO_OWNERS_YET} "
        if len(filings) > options.filing_limit:
            note += "Only the newest filings are shown. Raise filing_limit for more. "
        if not links:
            note += f"{_NAMES[state]} publishes no filing history here. "
        if any(portals.updated.values()):
            note += f"{_LOADED} "
        note = " ".join((*unread.values(), note))
        company = _filled(facts)
        return AdapterResult(
            data={
                "company": company,
                **({"not_read": {**unread}} if unread else {}),
                "missing_by_state": {state: _GAPS[state]},
                "tables_updated": {
                    f"{_HOSTS[state]}/{dataset}": day
                    for (_, dataset), day in portals.updated.items()
                },
                "note": f"{note}Fields without a value are left out.",
            },
            primitives=[_organization(company, portals)],
            source_urls=[str(facts["record_url"])]
            + [_page_url(state, dataset) for _, dataset in portals.updated],
            cache_ttl_seconds=0 if unread else _CACHE_SECONDS,
            partial=bool(unread),
            attribution=_credit(portals),
        )


def _unread(portals: _Portals) -> dict[str, str]:
    """For each state the parts that it did not send. A field from there is unknown, not empty."""
    return {
        state: (
            f"{_NAMES[state]} did not answer for {', '.join(parts)}. What these hold is unknown "
            f"and not absent. Ask again. {' '.join(dict.fromkeys(parts.values()))}"
        )
        for state, parts in portals.unread.items()
    }


def _credit(portals: _Portals) -> str | None:
    """The offices whose tables were read, in the order of the registers."""
    read = {state for state, _ in portals.updated}
    return ", ".join(office for state, office in _OFFICES.items() if state in read) or None


async def _every(
    states: Sequence[StateCode], calls: Sequence[Any]
) -> tuple[list[_Found], dict[StateCode, str]]:
    """Ask every state. One that fails is named, unless none answered."""
    replies = await asyncio.gather(*calls, return_exceptions=True)
    failed: dict[StateCode, str] = {}
    found: list[_Found] = []
    for state, reply in zip(states, replies, strict=True):
        if isinstance(reply, PergamonError):
            failed[state] = reply.message
            note_errors([reply])
        elif isinstance(reply, BaseException):
            raise reply
        else:
            found.append(reply)
    if failed and not found:
        _raise_first(replies)
    return found, failed


def _brief(key: _Key | _Hit) -> Facts:
    """What a search alone tells of a company whose full record could not be read."""
    table = key.table
    number = key.company if isinstance(key, _Hit) else key.id
    link = IOWA_PAGE
    if table is not IOWA:
        link = _record_url(table.state, table.dataset, table.key, number)
    facts: Facts = {"register_state": table.state, "business_id": number, "record_url": link}
    if isinstance(key, _Key):
        ending = _CO_ENDING.match(key.name)
        facts |= {"name": ending[1] if ending else key.name, "registered": key.day[:10]}
        facts["business_type"] = "TRADE NAME" if table is TRADE_NAMES else None
        facts["status_since"] = _iso(ending[3]) if ending else None
    return _filled(facts)


def _raise_first(replies: Sequence[Any]) -> NoReturn:
    raise next(reply for reply in replies if isinstance(reply, PergamonError))


def _roles(hits: Sequence[_Hit], company: Facts | None) -> list[tuple[Role, Facts]]:
    """Each role once, newest first. A role that a later filing gave to someone else is marked."""
    out: dict[tuple[Role, JsonValue], Facts] = {}
    for hit in hits:
        out.setdefault((hit.role, hit.party.get("designation")), {**hit.party})
    if company and hits[0].table is ACTIVE:
        now: dict[str, dict[str, JsonValue]] = {
            role: {_name_key(one["name"]): one.get("role_label") for one in _parties(company, some)}
            for role, some in (("principal", "principals"), ("agent", "agents"))
        }
        now["mail_contact"] = {_name_key(company.get("mailing_name")): None}
        for (role, _), party in out.items():
            if label := now[role].get(_name_key(party["name"]), _PAST_ROLE):
                party["role_label"] = label
    order: tuple[Role, ...] = ("principal", "agent", "mail_contact")
    return sorted(
        ((role, party) for (role, _), party in out.items()),
        key=lambda one: ("role_label" in one[1], order.index(one[0])),
    )


def _shares(rows: Sequence[Row]) -> list[JsonValue]:
    last = max((_filed(row) for row in rows), default=None)
    return [
        _filled(
            {
                "shares": int(float(_text(row, "stock_num_shrs") or 0)),
                "type": _text(row, "stock_type"),
                "par_value": float(_text(row, "stock_val_shr") or 0) or None,
            }
        )
        for row in rows
        if _filed(row) == last
    ]


def _ny_filing(row: Row) -> Facts:
    return _filled(
        {
            "filing_number": _text(row, "film_num"),
            "document": _text(row, "documenttype"),
            "filed": _text(row, "date_filed"),
            "effective": _text(row, "eff_date"),
            "name": _text(row, "corp_name"),
            "fictitious_name": _text(row, "fict_name"),
            "law": _text(row, "law"),
            "formed_where_it_comes_from": _iso(_text(row, "for_inc_date")),
            "dissolution_effective": _iso(_text(row, "dis_eff_date")),
        }
    )


def _co_filing(row: Row) -> Facts:
    return _filled(
        {
            "filing_number": _text(row, "transactionid"),
            "document": _text(row, "historydes"),
            "filed": _text(row, "receiveddate"),
            "effective": _text(row, "effectivedate"),
            "name": _text(row, "name"),
            "comment": _text(row, "comment"),
        }
    )


def _moment(day: JsonValue) -> datetime | None:
    return datetime.fromisoformat(day).replace(tzinfo=UTC) if isinstance(day, str) else None


def _table_day(facts: Facts, portals: _Portals) -> str | None:
    """The day on which the state last changed the table behind this record."""
    state, link = facts["register_state"], str(facts["record_url"])
    for (one, dataset), day in portals.updated.items():
        if one == state and day and (one == "IA" or f"/{dataset}." in link):
            return day
    return None


def _organization(facts: Facts, portals: _Portals) -> Organization:
    """A company as evidence. Its start is a fact in ``registered`` and not the age of the record,
    so ``published_at`` stays empty and ``updated_at`` has the day of the table."""
    state, number, name = (str(facts[key]) for key in ("register_state", "business_id", "name"))
    address = cast("str | None", facts.get("address") or facts.get("mailing_address"))
    parts = [facts.get(key) for key in ("status", "business_type")]
    if day := facts.get("registered"):
        parts.append(f"Registered {day}")
    return Organization(
        id=f"{PROVIDER}:{state}:{number}",
        provider=PROVIDER,
        title=name,
        summary=". ".join(str(part) for part in (*parts, address) if part) or None,
        name=name,
        legal_name=None
        if facts.get("business_type") in ("TRADE NAME", _TRADE_NAME)
        else str(facts.get("legal_name") or name),
        headquarters=cast("str | None", facts.get("address")),
        location=address,
        jurisdiction=cast("str | None", facts.get("formation_place")),
        identifiers={f"{state.lower()}_business_id": number},
        url=str(facts["record_url"]),
        updated_at=_moment(_table_day(facts, portals)),
        attributes=facts,
    )


def _party_item(facts: Facts) -> Primitive:
    company = as_object(facts.get("company", {}))
    name = str(facts["name"])
    number, state = str(company.get("business_id") or ""), str(company.get("register_state") or "")
    where = str(
        company.get("name")
        or (f"company {number} in {state}" if number else "a company that is no longer listed")
    )
    role = str(facts.get("designation") or facts["role"]).replace("_", " ").capitalize()
    shared = {
        "id": f"{PROVIDER}:{state}:{number}:{facts['role']}:{_name_key(name)}",
        "provider": PROVIDER,
        "title": name,
        "summary": f"{role} of {where}",
        "name": name,
        "identifiers": {f"{state.lower()}_business_id": number} if number else {},
        "url": company.get("record_url"),
        "attributes": facts,
    }
    if facts.get("party_type") == "organization":
        return Organization.model_validate(shared | {"location": facts.get("address")})
    return Person.model_validate(shared | {"roles": [role], "affiliations": [where]})


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [StateCompaniesAdapter(settings, http)]
