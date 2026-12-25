"""Companies paid by the US government, and who subcontracts to whom, from USAspending.

USAspending keeps up to three records per company registration. C and R count the money reported for
the registration itself, in awards that name a parent company and awards that name none. P counts
every award that named it as the parent company. The recipient list gives C and R apart, so they are
added up. The recipient page and the rankings already give their sum under C. Prime contractors and
grant holders report their own subawards, and the amounts hold typing errors.

The API ignores a filter it does not know and says so only in a message, so every answer is checked
for that message. Name searches match letters exactly, punctuation included, so a name is also
looked up by its rarest word. The subaward search has no filter for the prime recipient. Its awards
are listed first and the subawards are then read by award number.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Annotated, Any, Literal, cast
from urllib.parse import quote, urlsplit

from pydantic import AfterValidator, BaseModel, Field, JsonValue, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Award, Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory

_HOSTS = ("api.usaspending.gov",)
_API = "https://api.usaspending.gov/api/v2/"
_SITE = "https://www.usaspending.gov"
_FIRST_DAY = date(2007, 10, 1)  # searches reach back no further
_TTL_SECONDS = 3_600
_KEPT_ANSWERS = 400
_TIMEOUT_SECONDS = 60.0
_PAGE = 100  # most rows per page in the search endpoints
_NAMES_PER_PAGE = 1_000
_NAME_PAGES = 5
_WINDOW = 10_000  # deepest row the search endpoints return
_LAST_OFFSET = 9_900
_READ_ALL = 1_000  # rows read in full so that partial name matches can be dropped
_READ_PAIR = 4_000  # the same, when both the prime and the subcontractor are given
_PRIME_PAGES = 10
_IDS_PER_SEARCH = 400  # the search index refuses more than about 500 award numbers
_SHORTEST_AWARD_ID = 6  # numbers such as 0001 belong to thousands of awards

_PLACES = US_STATES | {
    "washington dc": "DC",
    "puerto rico": "PR",
    "guam": "GU",
    "virgin islands": "VI",
    "american samoa": "AS",
    "northern mariana islands": "MP",
}
# Our name for a kind of award, and the publisher's groups of award type codes.
_KINDS = {
    "contracts": ("contracts", "idvs"),
    "grants": ("grants",),
    "loans": ("loans",),
    "direct_payments": ("direct_payments",),
    "other": ("other_financial_assistance",),
}
_SECTORS = {"31-33": ["31", "32", "33"], "44-45": ["44", "45"], "48-49": ["48", "49"]}
_BUSINESS_TYPES = {
    "small_business": "small_business",
    "woman_owned": "woman_owned_business",
    "veteran_owned": "veteran_owned_business",
    "service_disabled_veteran_owned": "service_disabled_veteran_owned_business",
    "minority_owned": "minority_owned_business",
    "8a": "8a_program_participant",
    "hubzone": "historically_underutilized_business_firm",
    "nonprofit": "nonprofit",
}
# Short names people use for a company that USAspending lists under its registered name.
_REGISTERED = {
    "ibm": "International Business Machines",
    "ge": "General Electric",
    "hp": "Hewlett Packard",
    "hpe": "Hewlett Packard Enterprise",
    "ey": "Ernst & Young",
    "pwc": "PricewaterhouseCoopers",
    "bcg": "Boston Consulting Group",
    "saic": "Science Applications International",
    "gdit": "General Dynamics Information Technology",
    "bah": "Booz Allen Hamilton",
    "aws": "Amazon Web Services",
    "ups": "United Parcel Service",
    "fedex": "Federal Express",
    "adp": "Automatic Data Processing",
    "jnj": "Johnson & Johnson",
    "jj": "Johnson & Johnson",
    "pg": "Procter & Gamble",
    "spacex": "Space Exploration Technologies",
    "mit": "Massachusetts Institute of Technology",
    "caltech": "California Institute of Technology",
    "harvard": "Harvard College",
    "harvarduniversity": "Harvard College",
    "stanforduniversity": "Leland Stanford Junior University",
    "nyu": "New York University",
    "ucla": "University of California, Los Angeles",
    "ucsd": "University of California, San Diego",
    "ucsf": "University of California, San Francisco",
    "pennstate": "Pennsylvania State University",
    "pennstateuniversity": "Pennsylvania State University",
    "virginiatech": "Virginia Polytechnic Institute",
}
_AGENCY_NAMES = {
    "cisa": "Cybersecurity and Infrastructure Security Agency",
    "pentagon": "Department of Defense",
    "war": "Department of Defense",
    "usps": "United States Postal Service",
    "justice department": "Department of Justice",
    "state": "Department of State",
    "army corps engineers": "U.S. Army Corps of Engineers",
    "secret service": "U.S. Secret Service",
}
_ENDINGS = frozenset(
    (
        "inc incorporated corp corporation co company llc llp lllp lp ltd limited plc pc pllc the"
    ).split()
)
_SMALL_WORDS = frozenset({"of", "at", "in", "for", "the"})
_STRUCTURE = frozenset({"holding", "holdings", "usa", "america"})
_ENDING = re.compile(
    r"(?:[\s,]+\(?(?:inc(?:orporated)?|corp(?:oration)?|co(?:mpany)?|l\.?\s?l\.?\s?c|p?l\.?l\.?p|"
    r"l\.?p|p\.?c|p\.?l\.?l\.?c|ltd|limited|plc|the|and)\.?\)?|[\s,.&]+)$",
    re.IGNORECASE,
)
_UEI = re.compile(r"(?=.*\d)(?=.*[A-Za-z])[A-Za-z0-9]{12}")
_DUNS = re.compile(r"\d{9}")
_WEB = re.compile(r"(?:https?://)?(?:[\w-]+\.)+[a-z]{2,}(?:/\S*)?", re.IGNORECASE)
_RECORD = re.compile(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?:-([PCR]))?", re.IGNORECASE)
_AGENCY_FILLER = frozenset(
    {"of", "the", "and", "for", "us", "department", "dept", "united", "states"}
)
_APARTMENT = re.compile(r"\b(?:APT|APARTMENT)\b", re.IGNORECASE)
_HOME = "May be a home address"

_DUNS_NOTE = (
    "DUNS numbers come from Dun & Bradstreet, which limits their commercial and marketing use. "
    "Use the UEI to match companies."
)

Json = dict[str, Any]


def _state_code(value: str) -> str:
    key = " ".join(re.sub(r"[^\w\s]", "", value).casefold().split())
    code = _PLACES.get(key, key.upper())
    if code not in _PLACES.values():
        raise ValueError(f"Unknown state: {value}. Use a name or a code, such as Texas or TX")
    return code


State = Annotated[str, Field(min_length=2, max_length=40), AfterValidator(_state_code)]
Kind = Literal["contracts", "grants", "loans", "direct_payments", "other"]
Role = Literal["awarding", "funding"]
_CompanyText = Annotated[str, Field(min_length=2, max_length=200)]


class _Paged(BaseModel, extra="forbid", str_strip_whitespace=True):
    limit: int = Field(default=10, ge=1, le=100, description="How many rows to return.")
    offset: int = Field(
        default=0, ge=0, le=_LAST_OFFSET, description="How many matching rows to skip."
    )


class _Filters(_Paged):
    keyword: str | None = Field(
        default=None,
        min_length=3,
        max_length=100,
        description=(
            "A word or exact phrase in the award text, such as cybersecurity. It misses awards "
            "that describe the same work in other words, so naics or product_code finds more."
        ),
    )
    agency: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Federal department or agency, by name or short name, such as Homeland Security, "
            "DHS, Navy or CISA."
        ),
    )
    agency_role: Role = Field(
        default="awarding",
        description=(
            "awarding means the agency signed the award. funding means the agency paid for it, "
            "even when another agency signed."
        ),
    )
    naics: str | None = Field(
        default=None,
        pattern=r"^(\d{2}|\d{4}|\d{6}|31-33|44-45|48-49)$",
        description=(
            "Industry code with 2, 4 or 6 digits, such as 541512 for computer systems design or "
            "5415 for all computer services. Use 31-33 for all manufacturing, 44-45 for all retail "
            "and 48-49 for all transportation and warehousing."
        ),
    )
    product_code: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9]{1,4}$",
        description=(
            "Federal product or service code, or its first characters. DJ is IT security and D is "
            "all IT services."
        ),
    )
    state: State | None = Field(
        default=None,
        description="Where the company paid is located, as a name or code, such as Texas or TX.",
    )
    work_state: State | None = Field(
        default=None, description="Where the work is done, as a state name or code."
    )
    start_date: date | None = Field(
        default=None, description="First day to count, not before 2007-10-01."
    )
    end_date: date | None = Field(default=None, description="Last day to count.")

    @model_validator(mode="after")
    def _dates(self) -> _Filters:
        for day in (self.start_date, self.end_date):
            if day and day < _FIRST_DAY:
                raise ValueError("USAspending searches start at 2007-10-01, fiscal year 2008")
        if self.start_date and self.start_date > (self.end_date or date.today()):
            raise ValueError("start_date is after end_date or in the future")
        return self


class RecipientSearch(_Paged):
    query: str = Field(
        min_length=2,
        max_length=200,
        description=(
            "Company name such as Booz Allen, its 12-character UEI, its old 9-digit DUNS number "
            "or its web address. Leave out Inc or LLC if unsure."
        ),
    )
    state: State | None = Field(
        default=None,
        description=(
            "Only companies located in this state. The amounts then cover all years since "
            "October 2007 instead of the last 12 months."
        ),
    )
    award_kind: Kind | None = Field(
        default=None, description="Count one kind of award only. Leave out to count all kinds."
    )


class RecipientGet(_Paged):
    uei: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9]{12}$",
        description="The company's 12-character Unique Entity ID, such as JCBMLGPE6Z71.",
    )
    duns: str | None = Field(
        default=None, pattern=r"^\d{9}$", description="The company's old 9-digit DUNS number."
    )
    recipient_id: str | None = Field(
        default=None,
        min_length=36,
        max_length=200,
        description="A recipient_id from recipients.search, or a USAspending recipient page link.",
    )
    limit: int = Field(
        default=50, ge=1, le=100, description="How many child companies to return, largest first."
    )
    offset: int = Field(
        default=0, ge=0, le=_LAST_OFFSET, description="How many child companies to skip."
    )

    @model_validator(mode="after")
    def _one_id(self) -> RecipientGet:
        if sum(value is not None for value in (self.uei, self.duns, self.recipient_id)) != 1:
            raise ValueError("Give exactly one of uei, duns or recipient_id")
        if self.recipient_id and not _RECORD.search(self.recipient_id):
            raise ValueError("recipient_id must come from recipients.search")
        return self


class SubawardSearch(_Filters):
    recipient: _CompanyText | None = Field(
        default=None,
        description="Subcontractor that received the money, by name or 12-character UEI.",
    )
    prime: _CompanyText | None = Field(
        default=None,
        description=(
            "Prime contractor or grant holder that passed the money on, by name or UEI. A parent "
            "company's UEI also covers awards held by its child companies."
        ),
    )
    award_kind: Kind = Field(
        default="contracts",
        description="contracts returns subcontracts. grants returns money passed on from grants.",
    )
    min_amount: float | None = Field(
        default=None, ge=-1e12, le=1e12, description="Smallest subaward in dollars."
    )
    max_amount: float | None = Field(
        default=None, ge=-1e12, le=1e12, description="Largest subaward in dollars."
    )
    start_date: date | None = Field(
        default=None,
        description=(
            "First subaward date to count, back to 2007-10-01. Left out, it is the start of the "
            "third full fiscal year before this one."
        ),
    )
    sort: Literal["date", "amount", "recipient"] = Field(
        default="date",
        description="Order by subaward date, amount or name. The largest amounts are often typos.",
    )
    order: Literal["desc", "asc"] = Field(
        default="desc", description="desc puts the newest or largest first."
    )

    @model_validator(mode="after")
    def _amounts(self) -> SubawardSearch:
        if None not in (self.min_amount, self.max_amount) and (
            cast(float, self.min_amount) > cast(float, self.max_amount)
        ):
            raise ValueError("min_amount is larger than max_amount")
        return self


class RecipientTop(_Filters):
    fiscal_year: int | None = Field(
        default=None,
        ge=2008,
        le=2100,
        description=(
            "Federal fiscal year. 2026 runs from October 2025 through September 2026. Left out "
            "along with the dates, it is the last full fiscal year."
        ),
    )
    award_kind: Kind = Field(default="contracts", description="Kind of award to add up.")
    business_type: (
        Literal[
            "small_business",
            "woman_owned",
            "veteran_owned",
            "service_disabled_veteran_owned",
            "minority_owned",
            "8a",
            "hubzone",
            "nonprofit",
        ]
        | None
    ) = Field(default=None, description="Only companies registered as this type.")

    @model_validator(mode="after")
    def _one_period(self) -> RecipientTop:
        if self.fiscal_year and (self.start_date or self.end_date):
            raise ValueError("Give fiscal_year or dates, not both")
        if self.fiscal_year and self.fiscal_year > _fiscal_year(date.today()):
            raise ValueError("That fiscal year has not started")
        return self


@dataclass(frozen=True, slots=True)
class _Company:
    """How a company was asked for: an identifier, or the spellings to search."""

    identifier: str | None
    phrases: tuple[str, ...]
    note: str | None = None
    word: str | None = None  # the rarest word of a longer name

    def named(self, name: str | None) -> bool:
        return any(_has_name(phrase, name) for phrase in self.phrases)

    def owned(self, name: str | None) -> bool:
        """USAspending also finds a prime through its parent's name, which it does not return.

        A name without these letters at all was found that way. Letters inside a longer word, such
        as Leidos in Kaleidoscope, are a chance hit. Short names hit too many parents by chance.
        """
        joined = "".join(_words(name))
        wanted = ["".join(_core(phrase)) for phrase in self.phrases]
        return min(map(len, wanted)) > 3 and not any(word in joined for word in wanted)

    def rank(self, name: str, paid: bool) -> int:
        """Its own name, then names that start with it or hold it. Paid companies go first."""
        plain = _core(name)
        joined = "".join(plain)
        bare = "".join(w for w in plain if w not in _STRUCTURE) or joined
        wanted = ["".join(_core(phrase)) for phrase in self.phrases]
        if joined in wanted or bare in wanted:
            return 0 if paid else 3
        if any(_starts(plain, word) for word in wanted):
            return 1 if paid else 5
        if any(len(_core(phrase)) > 1 for phrase in self.phrases):
            return 2 if paid else 6
        return 4 if paid else 6


@dataclass(frozen=True, slots=True)
class _Agency:
    label: str
    filters: tuple[Json, ...]


@dataclass(slots=True)
class _Found:
    rows: list[Json]
    total: int | None
    more: bool
    at_most: int | None = None


def _fiscal_year(day: date) -> int:
    return day.year + (day.month >= 10)


def _year_dates(year: int) -> tuple[date, date]:
    return date(year - 1, 10, 1), date(year, 9, 30)


def _words(text: str | None) -> tuple[str, ...]:
    plain = (text or "").casefold().replace("\u2019", "'").replace("'", "")
    plain = re.sub(r"(?<=\w)&(?=\w)", "", plain)
    plain = re.sub(r"\b(\w)\.(?=\w\b)", r"\1", plain)
    return tuple(word for word in re.findall(r"[^\W_]+", plain) if word != "and")


def _core(text: str | None) -> tuple[str, ...]:
    words = list(_words(text))
    while len(words) > 1 and words[-1] in _ENDINGS:
        words.pop()
    while len(words) > 1 and words[0] == "the":
        words.pop(0)
    return tuple(words)


def _main_words(words: Sequence[str]) -> set[str]:
    return set(words) - _SMALL_WORDS or set(words)


def _starts(words: Sequence[str], joined: str) -> bool:
    run = ""
    for word in words:
        run += word
        if run == joined:
            return True
        if len(run) >= len(joined):
            break
    return False


def _has_name(phrase: str, name: str | None) -> bool:
    """Whole words in a row, however they are spaced. Apple is not found in Appleton."""
    joined, words = "".join(_core(phrase)), _words(name)
    return any(_starts(words[start:], joined) for start in range(len(words)))


def _written(phrase: str, name: str) -> str | None:
    """The part of a registered name that spells the phrase, with its own punctuation."""
    letters = r"[\W_]*".join(map(re.escape, "".join(_core(phrase))))
    found = re.search(rf"(?<![^\W_]){letters}(?![^\W_])", name, re.IGNORECASE)
    return found[0].upper() if found else None


def _shorten(text: str) -> str:
    """The name without a leading The or a legal ending, keeping its punctuation."""
    text = re.sub(r"^the\s+(?=\S)", "", text, flags=re.IGNORECASE)
    while (shorter := _ENDING.sub("", text)) != text and len(shorter) > 1:
        text = shorter
    return text


def _spellings(name: str) -> list[str]:
    """USAspending matches letters exactly, so try the usual ways to write the same name."""
    base = _shorten(" ".join(name.replace("\u2019", "'").split())).upper()
    found = [base]
    if re.search(r"&|\sAND\s", base):
        found += [re.sub(r"\s*&\s*|\sAND\s", word, base) for word in (" & ", " AND ", "&")]
    if re.fullmatch(r"[A-Z](?:\.?\s?[A-Z]){1,3}\.?", base):
        letters = re.findall("[A-Z]", base)
        found += [".".join(letters) + ".", ". ".join(letters) + ".", " ".join(letters)]
        found.append("".join(letters))
    if "'" in base:
        found.append(base.replace("'", ""))
    elif re.match(r"O(?:BR|[CDHKMNR])[AEIOU]\w{3,}", base):
        found.append(f"O'{base[1:]}")
    elif re.match(r"[A-Z]{3,}S\b", base):
        found.append(re.sub(r"^([A-Z]+)S\b", r"\1'S", base))
    parts = re.split(r"[\s-]+", base)
    if len(parts) == 2 and all(part.isalnum() for part in parts):
        found += [" ".join(parts), "-".join(parts), "".join(parts)]
    return list(dict.fromkeys(found))


def _company(text: str) -> _Company:
    text = " ".join(text.split())
    if _UEI.fullmatch(text) or _DUNS.fullmatch(text):
        return _Company(text.upper(), ())
    note = None
    if _WEB.fullmatch(text) and not re.search(r"\.(?:inc|llc|co)$", text, re.IGNORECASE):
        host = urlsplit(text if "//" in text else f"//{text}").hostname or ""
        text = host.split(".")[-2]
        note = f"USAspending has no websites, so this searched for the name {text}."
    if not _core(text):
        raise InvalidOptions("Give a company name with letters or digits")
    phrases = _spellings(text)
    if registered := _REGISTERED.get("".join(_core(text))):
        phrases = [*_spellings(registered), *phrases]
        if registered.casefold() != text.casefold():
            note = f"This also searched for {registered}, the registered name of {text}."
    return _Company(None, tuple(phrases), note)


def _split_state(text: str) -> tuple[str, str] | None:
    """Acme Roofing, TX and Acme Roofing in Texas become a name and a state."""
    names = "|".join(sorted(_PLACES, key=len, reverse=True))
    codes = "|".join(sorted(set(_PLACES.values())))
    match = re.fullmatch(rf"(.+?)(?:,|\s+in\b|\s)\s*((?i:{names})|{codes})\.?", text)
    return (match[1].strip(" ,"), _state_code(match[2])) if match else None


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _text(value: object) -> str | None:
    return " ".join(value.split()) or None if isinstance(value, str) else None


def _money(value: float) -> str:
    return f"${value:,.2f}".removesuffix(".00")


def _day(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _rows(payload: Any, needed: Iterable[str], what: str) -> list[Json]:
    rows = payload.get("results") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise UpstreamError(f"USAspending changed its {what}. The results are missing")
    if missing := sorted({name for name in needed for row in rows if name not in row}):
        raise UpstreamError(
            f"USAspending changed its {what}. These columns are missing: {', '.join(missing)}"
        )
    return rows


def _place(location: Json) -> tuple[Json, str | None]:
    """An address with the publisher's own parts, and the same address on one line."""
    postcode = _text(location.get("zip5") or location.get("zip"))
    ending = _text(location.get("zip4"))
    if postcode and ending and len(ending) == 4:
        postcode = f"{postcode}-{ending}"
    lines = [_text(location.get(f"address_line{n}")) for n in (1, 2, 3)]
    street = ", ".join(dict.fromkeys(line for line in lines if line)) or None
    address = {
        "street": street,
        "city": _text(location.get("city_name")),
        "county": _text(location.get("county_name")),
        "state": _text(location.get("state_code")),
        "zip": postcode,
        "foreign_province": _text(location.get("foreign_province")),
        "foreign_postal_code": _text(location.get("foreign_postal_code")),
        "country": _text(location.get("country_name")),
        "country_code": _text(
            location.get("location_country_code") or location.get("country_code")
        ),
        "congressional_district": _text(location.get("congressional_code")),
        "label": _HOME if street and _APARTMENT.search(street) else None,
    }
    shown = [address["city"], address["state"] or address["country"]]
    return address, ", ".join(part for part in shown if part) or None


def _record_link(record: str | None) -> str | None:
    return f"{_SITE}/recipient/{record}/latest" if record else None


def _amount_check(amount: float | None, number: str | None, prime: float | None) -> str | None:
    if amount is None:
        return None
    whole = str(int(abs(amount)))
    runs = re.findall(r"\d+", number or "")
    if len(whole) >= 7 and not whole.endswith("000") and any(whole in run for run in runs):
        return "Repeats the digits of the subaward's own number. Probably a typing error"
    if prime and 0 < prime < amount:
        return f"Higher than the whole prime award of {_money(prime)}. Check it before use"
    return None


_SUB_COLUMNS = {
    "Sub-Award ID": "subaward_number",
    "Sub-Award Type": "subaward_type",
    "Sub-Awardee Name": "recipient",
    "Sub-Recipient UEI": "recipient_uei",
    "sub_award_recipient_id": "recipient_id",
    "Sub-Award Date": "subaward_date",
    "Sub-Award Amount": "amount",
    "Sub-Award Description": "description",
    "Prime Recipient Name": "prime_recipient",
    "Prime Award Recipient UEI": "prime_recipient_uei",
    "prime_award_recipient_id": "prime_recipient_id",
    "Prime Award ID": "prime_award_id",
    "prime_award_generated_internal_id": "prime_award_key",
    "Awarding Agency": "awarding_agency",
    "Awarding Sub Agency": "awarding_sub_agency",
}
_SUB_FIELDS = [
    *_SUB_COLUMNS,
    "Sub-Recipient Location",
    "Sub-Award Primary Place of Performance",
    "NAICS",
    "PSC",
    "Assistance Listing",
]
_SORTS = {"date": "Sub-Award Date", "amount": "Sub-Award Amount", "recipient": "Sub-Awardee Name"}
_PRIME_FIELDS = ["Award ID", "Award Amount", "Description", "Start Date", "End Date"]
_YEAR_COLUMNS = {
    "contracts": "Contract_Obligations",
    "contract_vehicles": "Idv_Obligations",
    "grants": "Grant_Obligations",
    "direct_payments": "Direct_Obligations",
    "loans": "Loan_Obligations",
    "other": "Other_Obligations",
}


class UsaspendingRecipientsAdapter(SourceAdapter):
    provider_id = "usaspending-recipients"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._memory = Memory(_TTL_SECONDS)
        self._asked: set[str] = set()
        self._slots = max(1, settings.max_concurrency_per_host)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"recipients.search", "recipients.get", "subawards.search", "recipients.top"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="USAspending recipients and subawards",
            description=(
                "Federal contractors and grant holders with yearly totals, parent companies and "
                "former names, plus who subcontracts to whom."
            ),
            homepage=_SITE,
            license=(
                "U.S. Government public data. DUNS numbers come from Dun & Bradstreet, which "
                "limits their commercial and marketing use"
            ),
            attribution="USAspending.gov / U.S. Department of the Treasury",
            capabilities=(
                CapabilityDescriptor(
                    id="recipients.search",
                    summary=(
                        "Find a federal contractor or grant recipient by company name, UEI or "
                        "DUNS and see its federal award total."
                    ),
                    input_model=RecipientSearch,
                ),
                CapabilityDescriptor(
                    id="recipients.get",
                    summary=(
                        "Look up one contractor by UEI for its yearly federal totals, parent and "
                        "child companies, former names, business types and address."
                    ),
                    input_model=RecipientGet,
                ),
                CapabilityDescriptor(
                    id="subawards.search",
                    summary=(
                        "See which subcontractors a federal prime contractor uses, or which primes "
                        "a subcontractor works for, with each subaward's date, amount and work."
                    ),
                    input_model=SubawardSearch,
                ),
                CapabilityDescriptor(
                    id="recipients.top",
                    summary=(
                        "Rank the companies that win the most federal contract or grant money from "
                        "an agency, industry, product code, keyword or state."
                    ),
                    input_model=RecipientTop,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "recipients.search":
            return await self._search(cast(RecipientSearch, options))
        if capability_id == "recipients.get":
            return await self._get(cast(RecipientGet, options))
        if capability_id == "subawards.search":
            return await self._subawards(cast(SubawardSearch, options))
        if capability_id == "recipients.top":
            return await self._top(cast(RecipientTop, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _read(self, path: str, body: Json | None = None) -> Any:
        key = path + json.dumps(body, sort_keys=True)
        if len(self._asked) >= _KEPT_ANSWERS:
            self._memory, self._asked = Memory(_TTL_SECONDS), set()
        self._asked.add(key)
        return await self._memory.remember(key, lambda: self._fetch(path, body))

    async def _fetch(self, path: str, body: Json | None) -> Any:
        """One JSON answer, or None when USAspending says that the record does not exist."""
        if body is None:
            result = await self._http.get(
                _API + path, allowed_hosts=_HOSTS, timeout_seconds=_TIMEOUT_SECONDS
            )
        else:
            result = await self._http.post_json(
                _API + path, allowed_hosts=_HOSTS, json_body=body, timeout_seconds=_TIMEOUT_SECONDS
            )
        if result.status_code == 400 and re.search(r"not found|not listed as", result.text):
            return None
        if result.status_code == 422 and "too complex" in result.text:
            raise InvalidOptions(
                "USAspending could not process this many filters at once. Use fewer filters or a "
                "shorter period"
            )
        if result.status_code in (400, 422):
            reason = " ".join(result.text.split())[:300]
            raise UpstreamRejected(f"USAspending refused the request: {reason}")
        if result.status_code == 403:
            raise UpstreamError(
                "USAspending's firewall refused the request. Wait a minute, then try again or use "
                "another spelling",
                upstream_status=403,
            )
        ensure_success(result, provider="USAspending")
        payload = result.json()
        messages = payload.get("messages") if isinstance(payload, dict) else None
        for message in messages if isinstance(messages, list) else []:
            if "were not used" in str(message):
                raise UpstreamError(f"USAspending ignored a filter. {message}")
        return payload

    async def _gather(self, calls: Sequence[tuple[str, Json]]) -> list[Any]:
        return list(await asyncio.gather(*(self._read(path, body) for path, body in calls)))

    async def _updated(self) -> str:
        payload = await self._read("awards/last_updated/")
        try:
            day = datetime.strptime(payload["last_updated"], "%m/%d/%Y")
        except (KeyError, TypeError, ValueError) as exc:
            raise UpstreamError("USAspending did not give the date of its data") from exc
        return day.date().isoformat()

    async def _codes(self, kind: str) -> list[list[str]]:
        """Award type codes, read live because the publisher adds new ones."""
        payload = await self._read("references/award_types/")
        groups = [
            list(payload.get(name) or []) if isinstance(payload, dict) else []
            for name in _KINDS[kind]
        ]
        if not all(groups):
            raise UpstreamError(f"USAspending changed its award types. {kind} is missing")
        return groups

    # Companies

    async def _names(
        self, keyword: str, kind: str | None, pages: int | None = None
    ) -> tuple[list[Json], int]:
        """Records whose name, UEI or DUNS holds these letters, and how many were not read.

        Pages by amount repeat and lose rows, because thousands share the amount 0. A list that can
        be read whole is therefore read by name. A longer one is read from the best paid down.
        """
        body = {
            "keyword": keyword,
            "award_type": {"other": "other_financial_assistance", None: "all"}.get(kind, kind),
            "limit": _NAMES_PER_PAGE,
            "order": "desc",
        }
        columns = ("id", "name", "uei", "duns", "recipient_level", "amount")
        most = pages or _NAME_PAGES
        rows: list[Json] = []
        total, sort, number = 0, "amount", 1
        while number <= most:
            payload = await self._read("recipient/", {**body, "page": number, "sort": sort})
            rows += _rows(payload, columns, "recipient list")
            found = (payload.get("page_metadata") or {}).get("total")
            if not isinstance(found, int):
                raise UpstreamError("USAspending did not say how many recipients match")
            total = found
            if number == 1 and sort == "amount" and len(rows) < total <= most * _NAMES_PER_PAGE:
                rows, sort = [], "name"
                continue
            if len(rows) >= total:
                break
            number += 1
        return rows, max(0, total - len({row["id"] for row in rows}))

    async def _in_state(
        self, phrases: Sequence[str], state: str, kind: str | None
    ) -> tuple[list[Json], int]:
        body = {
            "filters": {
                "recipient_search_text": list(phrases),
                "recipient_locations": [{"country": "USA", "state": state}],
                "time_period": [_period(_FIRST_DAY, date.today())],
                **({"award_type_codes": sum(await self._codes(kind), [])} if kind else {}),
            },
            "limit": _PAGE,
        }
        rows: list[Json] = []
        for number in range(1, _NAME_PAGES + 1):
            payload = await self._read(
                "search/spending_by_category/recipient/", {**body, "page": number}
            )
            rows += _rows(payload, ("recipient_id", "name", "uei", "code", "amount"), "ranking")
            if not _has_next(payload):
                return _as_records(rows), 0
        return _as_records(rows), 1

    async def _spelled(
        self, company: _Company, kind: str | None = None
    ) -> tuple[_Company, list[Json], int]:
        """The company with every spelling in the recipient list, found by its rarest word.

        A search for UNIVERSITY OF CALIFORNIA LOS ANGELES misses the name with a comma, and MC DEAN
        misses M. C. DEAN. Also returns the records that hold the word and how many were not read.
        """
        name = company.phrases[0] if company.phrases else ""
        words = sorted(set(re.findall(r"[^\W_]{3,}", name)), key=lambda word: (-len(word), word))
        if len(_core(name)) < 2 or not words:
            return company, [], 0
        words = words[:4]
        firsts = await asyncio.gather(*(self._names(word, kind, 1) for word in words))
        sizes = [
            (len(rows) + unread, word) for (rows, unread), word in zip(firsts, words, strict=True)
        ]
        word = min(sizes)[1]
        rows, unread = await self._names(word, kind)
        written = [
            text
            for row in rows
            for phrase in company.phrases
            if company.named(row["name"]) and (text := _written(phrase, row["name"]))
        ]
        phrases = tuple(dict.fromkeys([*company.phrases, *written]))
        return replace(company, phrases=phrases, word=word), rows, unread

    async def _find(
        self, company: _Company, state: str | None, kind: str | None
    ) -> tuple[list[Json], list[Json], str | None]:
        """Records with the whole name, records that come near it, and a note on unread ones."""
        if company.identifier:
            asked = company.identifier
            rows, _ = await (
                self._in_state([asked], state, kind) if state else self._names(asked, kind)
            )
            return [row for row in rows if asked in (row["uei"], row["duns"])], [], None
        spelled, records, left = await self._spelled(company, None if state else kind)
        if state:
            texts = [list(spelled.phrases), *([[spelled.word]] if spelled.word else [])]
            parts = await asyncio.gather(*(self._in_state(text, state, kind) for text in texts))
        else:
            parts = [
                (records, left),
                *await asyncio.gather(*(self._names(phrase, kind) for phrase in company.phrases)),
            ]
        rows = [row for part, _ in parts for row in part]
        cut = [part[-1]["amount"] or 0 for part, unread in parts if unread and part]
        note = None
        if cut:
            note = "Too many names hold these letters to read them all, so " + (
                "smaller companies may be missing. Add another word of the name."
                if max(cut) > 0
                else "some with no award in this period may be missing."
            )
        named = [row for row in rows if company.named(row["name"])]
        words = _core(company.phrases[0])
        if len(words) > 1:
            wanted = _main_words(words)
            near = [
                r for r in rows if wanted <= set(_words(r["name"])) and not company.named(r["name"])
            ]
        else:
            near = [r for r in rows if any(w.startswith(words[0]) for w in _words(r["name"]))]
            near = [] if named else near
            if not state and not _paid(named) and 7 <= len(words[0]) <= 20:
                near += await self._split_word(words[0], kind)
        return named, near, note

    async def _split_word(self, joined: str, kind: str | None) -> list[Json]:
        """Companies whose name is this one word written as two."""
        pairs = [f"{joined[:n]} {joined[n:]}" for n in range(3, len(joined) - 2)]
        found = await asyncio.gather(*(self._names(pair.upper(), kind) for pair in pairs))
        return [row for rows, _ in found for row in rows if _has_name(joined, row["name"])]

    async def _search(self, options: RecipientSearch) -> AdapterResult:
        company, state, kind = _company(options.query), options.state, options.award_kind
        notes = [company.note] if company.note else []
        rows, near, unread = await self._find(company, state, kind)
        if not rows and not state and (split := _split_state(options.query)):
            narrowed = _company(split[0])
            found = await self._find(narrowed, split[1], kind)
            if found[0]:
                (rows, near, unread), company, state = found, narrowed, split[1]
                notes.append(f"No name holds all of that, so {state} was used as the state.")
        if near and not _paid(rows):
            notes.append(
                "No company with exactly this name got money in this period, so names with the "
                "same words or letters are listed too."
                if rows
                else "No exact match. These names hold the same words or letters."
            )
            rows = rows + near
        records = _merge(rows, by_state=state is not None)
        records.sort(
            key=lambda row: (
                0 if company.identifier else company.rank(row["name"], row["_sort"] > 0),
                -(row["_sort"]),
                row["name"],
                row["id"],
            )
        )
        if records and not company.identifier and all(row["_sort"] <= 0 for row in records):
            notes.append(
                "None of these got federal money in this period. The money may sit under another "
                "registered name, such as a parent company or a university's board of trustees."
            )
        for row in records:
            del row["_sort"]
        shown = records[options.offset : options.offset + options.limit]
        period: Json
        if state:
            period = {"start": _FIRST_DAY.isoformat(), "end": date.today().isoformat()}
            notes.append(
                f"Amounts add up awards since fiscal year 2008 that give an address in {state}."
            )
        else:
            period = {"covers": "last 12 months"}
            notes.append(
                "A company with no awards in the last 12 months shows 0. recipients.get has every "
                "year since fiscal year 2008."
            )
        if len(records) > 1:
            notes.append(
                "Each row is one registration, and a large company holds many. A row marked "
                "is_parent also adds up the awards that name it as the parent company."
            )
        if unread:
            notes.append(unread)
        if not shown and records:
            notes.append("The list ends before this offset.")
        if not records:
            other = await self._other_kinds(company, state, kind) if kind else None
            notes.append(other or _no_company(options.query, state is not None))
        if any(row["duns"] for row in shown):
            notes.append(_DUNS_NOTE)
        data = {
            "recipients": shown,
            "count": len(shown),
            "total": None if unread else len(records),
            "period": period,
            "state": state,
            "award_kind": kind or "all",
            "data_updated": await self._updated(),
            "notes": notes,
        }
        following = options.offset + len(shown)
        return self._result(
            data,
            "recipient/" if not state else "search/spending_by_category/recipient/",
            following if shown and len(records) > following else None,
            [_organization(row) for row in shown],
        )

    async def _other_kinds(self, company: _Company, state: str | None, kind: str) -> str | None:
        """Say which kinds of award a company holds when it has none of the kind asked for."""
        others = [name for name in _KINDS if name != kind]
        found = await asyncio.gather(*(self._find(company, state, name) for name in others))
        held = [name for name, (rows, _, _) in zip(others, found, strict=True) if rows]
        if not held:
            return None
        return (
            f"USAspending lists this name, but with no awards of the kind {kind}. It holds "
            f"{', '.join(held)}. Leave out award_kind to see it."
        )

    async def _get(self, options: RecipientGet) -> AdapterResult:
        others: list[str] = []
        if options.recipient_id:
            match = cast(re.Match[str], _RECORD.search(options.recipient_id))
            record = match[1].lower()
        else:
            asked = options.uei.upper() if options.uei else cast(str, options.duns)
            rows, _ = await self._names(asked, None)
            hits = [row for row in rows if asked in (row["uei"], row["duns"])]
            if not hits:
                raise ResourceNotFound(
                    f"USAspending has no recipient with {asked}. The company may never have held a "
                    "federal award in its own name. Try recipients.search with its name, or "
                    "subawards.search if it only works as a subcontractor"
                )
            record = hits[0]["id"][:-2]
            others = sorted({row["id"][:-2] for row in hits} - {record})
        profiles = await asyncio.gather(
            *(self._read(f"recipient/{record}-{level}/") for level in "PCR")
        )
        parent, child, single = (cast(Json | None, profile) for profile in profiles)
        for profile in (parent, child, single):
            for name in ("name", "uei", "location", "alternate_names", "total_transaction_amount"):
                if profile is not None and name not in profile:
                    raise UpstreamError(
                        f"USAspending changed its recipient page. {name} is missing"
                    )
        own, own_level = (child, "C") if child else (single, "R")
        main = parent or own
        if main is None:
            raise ResourceNotFound(f"USAspending has no recipient record {record}")
        years = await self._years(
            f"{record}-{own_level}" if own else None, f"{record}-P" if parent else None
        )
        children = await self._children(main, record) if parent else []
        shown = children[options.offset : options.offset + options.limit]
        page_id = main["recipient_id"]
        types = [str(value) for value in main.get("business_types") or []]
        address, place = _place(main["location"] or {})
        if {"individuals", "sole_proprietorship"} & set(types):
            address["label"] = _HOME
        name = _text(main["name"]) or "Name not given"
        names = {_text(value) for value in main["alternate_names"] or []} - {None, name}
        links = [own, parent] if own else [parent]
        recipient: Json = {
            "id": record,
            "recipient_id": page_id,
            "name": name,
            "uei": main.get("uei"),
            "duns": main.get("duns"),
            "is_parent": parent is not None,
            "other_names": sorted(cast(set[str], names)),
            "business_types": types,
            "address": address,
            "parent_companies": _parents(links, record),
            "own_last_12_months": _totals(own),
            "as_parent_last_12_months": _totals(parent),
            "link": _record_link(page_id),
        }
        notes = [
            "own amounts were reported under this registration. as_parent amounts come from awards "
            "that named it as the parent company, its own awards included. It can be less than "
            "own, because many grants name no parent and a company can change parents.",
            "Amounts are money promised to the company, less money taken back. They are not "
            "payments, revenue or profit. Defense contracts appear about 90 days late.",
            "The latest fiscal year is not complete.",
        ]
        if others:
            notes.append(
                "This number also belongs to other records, listed in other_records. The best paid "
                "one is shown."
            )
        if any(row["is_self"] for row in children):
            notes.append(
                "The child company marked is_self is this company, for awards that name it as its "
                "own parent. total counts it."
            )
        if any(row["duns"] for row in [recipient, *shown]):
            notes.append(_DUNS_NOTE)
        data = {
            "recipient": recipient,
            "fiscal_years": years,
            "child_companies": shown,
            "count": len(shown),
            "total": len(children),
            "other_records": others,
            "data_updated": await self._updated(),
            "notes": notes,
        }
        primitives: list[Primitive] = [
            Organization(
                id=record,
                provider=self.provider_id,
                title=name,
                name=name,
                url=recipient["link"],
                headquarters=place,
                location=place,
                identifiers=_identifiers(recipient),
                labels=types,
                attributes={
                    "other_names": recipient["other_names"],
                    "parent_companies": recipient["parent_companies"],
                    "own_last_12_months": recipient["own_last_12_months"],
                    "as_parent_last_12_months": recipient["as_parent_last_12_months"],
                    "fiscal_years": cast(JsonValue, years),
                },
            ),
            *(_organization(row) for row in shown if row["id"] != record),
        ]
        following = options.offset + len(shown)
        return self._result(
            data,
            f"recipient/{page_id}/",
            following if shown and len(children) > following else None,
            primitives,
        )

    async def _years(self, own: str | None, parent: str | None) -> list[Json]:
        ids = {"own": own, "as_parent": parent}
        period = _period(_FIRST_DAY, date.today())
        asked = [(name, record) for name, record in ids.items() if record]
        answers = await self._gather(
            [
                (
                    "search/spending_over_time/",
                    {
                        "group": "fiscal_year",
                        "filters": {"recipient_id": record, "time_period": [period]},
                    },
                )
                for _, record in asked
            ]
        )
        years: dict[int, Json] = {}
        for (name, _), payload in zip(asked, answers, strict=True):
            columns = ("time_period", "aggregated_amount", *_YEAR_COLUMNS.values())
            for row in _rows(payload, columns, "yearly totals"):
                year = int(row["time_period"]["fiscal_year"])
                start, end = _year_dates(year)
                entry = years.setdefault(
                    year,
                    {
                        "fiscal_year": year,
                        "start": start.isoformat(),
                        "end": end.isoformat(),
                        "own": None,
                        "as_parent": None,
                    },
                )
                amounts = {key: row[column] for key, column in _YEAR_COLUMNS.items()}
                entry[name] = {"total": round(row["aggregated_amount"], 2), **amounts}
        return [years[year] for year in sorted(years, reverse=True)]

    async def _children(self, parent: Json, record: str) -> list[Json]:
        number = parent.get("uei") or parent.get("duns")
        if not number:
            return []
        answers = await asyncio.gather(
            *(self._read(f"recipient/children/{number}/?year={year}") for year in ("all", "latest"))
        )
        columns = ("recipient_id", "name", "uei", "duns", "amount", "state_province")
        everything, latest = (_rows(answer or [], columns, "child list") for answer in answers)
        recent = {row["recipient_id"]: _number(row["amount"]) for row in latest}
        children = [
            {
                "id": row["recipient_id"][:-2],
                "recipient_id": row["recipient_id"],
                "name": _text(row["name"]) or "Name not given",
                "uei": row["uei"],
                "duns": row["duns"],
                "is_self": row["recipient_id"][:-2] == record,
                "state": row["state_province"],
                "amount_last_12_months": recent.get(row["recipient_id"]),
                "amount_since_fiscal_year_2008": _number(row["amount"]),
                "link": _record_link(row["recipient_id"]),
            }
            for row in everything
        ]
        return sorted(
            children,
            key=lambda row: (
                -(row["amount_last_12_months"] or 0),
                -(row["amount_since_fiscal_year_2008"] or 0),
                row["id"],
            ),
        )

    # Agencies

    async def _agency(self, asked: str, role: str) -> _Agency:
        """One department or agency. Two that fit equally well are an error, not a guess."""
        wanted = _agency_words(asked)
        name = _AGENCY_NAMES.get(" ".join(wanted), asked)
        wanted = _agency_words(name) or wanted
        departments = _rows(
            await self._read("references/toptier_agencies/"),
            ("agency_name", "abbreviation"),
            "agency list",
        )
        for row in departments:
            if name.upper() == row["abbreviation"] or (
                wanted and wanted == _agency_words(row["agency_name"])
            ):
                label = row["agency_name"]
                return _Agency(label, ({"type": role, "tier": "toptier", "name": label},))
        texts = [name, " ".join(wanted), max(wanted, key=len, default=name)]
        for text in dict.fromkeys(text for text in texts if len(text) > 1):
            payload = await self._read(
                "autocomplete/awarding_agency/", {"search_text": text, "limit": 500}
            )
            rows = [
                (row["toptier_agency"]["name"], row["subtier_agency"])
                for row in _rows(payload, ("toptier_agency", "subtier_agency"), "agency search")
                if row["subtier_agency"]
            ]
            exact = [
                (top, sub["name"])
                for top, sub in rows
                if name.upper() == sub["abbreviation"] or wanted == _agency_words(sub["name"])
            ]
            near = [
                (top, sub["name"])
                for top, sub in rows
                if wanted and set(wanted) <= set(_agency_words(sub["name"]))
            ]
            hits = exact or near
            if len({_agency_words(sub) for _, sub in hits}) > 1 and not (
                exact and len({top for top, _ in exact}) < 3
            ):
                break
            if len({top for top, _ in hits}) > 2:
                break
            if hits:
                return _Agency(
                    hits[0][1],
                    tuple(
                        {"type": role, "tier": "subtier", "name": sub, "toptier_name": top}
                        for top, sub in hits
                    ),
                )
        else:
            hits = []
        choices = " or ".join(f"{sub} ({top})" for top, sub in hits[:8])
        raise InvalidOptions(
            f"More than one agency fits {asked}. Give one full name: {choices}"
            if choices
            else f"USAspending lists no agency named {asked}. Try its full name or its department"
        )

    async def _filters(
        self, options: _Filters, start: date, end: date, kind: str
    ) -> tuple[Json, _Agency | None]:
        agency = await self._agency(options.agency, options.agency_role) if options.agency else None
        filters: Json = {
            "award_type_codes": sum(await self._codes(kind), []),
            "time_period": [_period(start, end)],
        }
        if agency:
            filters["agencies"] = list(agency.filters)
        if options.keyword:
            filters["keywords"] = [options.keyword]
        if options.naics:
            filters["naics_codes"] = _SECTORS.get(options.naics, [options.naics])
        if options.product_code:
            filters["psc_codes"] = [options.product_code.upper()]
        if options.state:
            filters["recipient_locations"] = [{"country": "USA", "state": options.state}]
        if options.work_state:
            filters["place_of_performance_locations"] = [
                {"country": "USA", "state": options.work_state}
            ]
        return filters, agency

    # Subawards

    async def _prime_awards(
        self, company: _Company, filters: Json, start: date, numbers: Sequence[str] = ()
    ) -> tuple[list[str], set[str], list[str]]:
        """Numbers and keys of a prime's awards that have subawards, and what was left out.

        With numbers, only those awards are looked up.
        """
        asked = [company.identifier] if company.identifier else list(company.phrases)
        shared = ("award_type_codes", "agencies", "naics_codes", "psc_codes")
        # An award without a change of its own in the period can still have a new subaward.
        first = _FIRST_DAY if numbers else max(_FIRST_DAY, start - timedelta(days=730))
        body: Json = {
            "filters": {
                **{name: filters[name] for name in shared if name in filters},
                "recipient_search_text": asked,
                "time_period": [_period(first, date.today())],
                **({"award_ids": list(numbers)} if numbers else {}),
            },
            "limit": _PAGE,
            "sort": "subaward_obligation",
            "spending_level": "subawards",
        }
        path = "search/spending_by_subaward_grouped/"
        columns = ("award_id", "subaward_count", "award_generated_internal_id")
        awards: dict[str, str] = {}
        complete = False
        calls = [(path, {**body, "order": "asc", "page": 1})]
        calls += [(path, {**body, "order": "desc", "page": n + 1}) for n in range(_PRIME_PAGES)]
        for first_call in range(0, len(calls), self._slots):
            for number, payload in enumerate(
                await self._gather(calls[first_call : first_call + self._slots]), first_call
            ):
                rows = _rows(payload, columns, "list of awards with subawards")
                awards |= {
                    row["award_generated_internal_id"]: str(row["award_id"])
                    for row in rows
                    if row["subaward_count"]
                }
                if number and (len(rows) < _PAGE or not rows[-1]["subaward_count"]):
                    complete = True
            if complete:
                break
        notes = []
        if not complete:
            notes.append(
                f"This company has more than {_PRIME_PAGES * _PAGE:,} awards with subawards. Only "
                "the ones with the most subaward money were searched, so subawards are missing. "
                "Add an agency, an industry or a shorter period."
            )
        short = [key for key, number in awards.items() if len(number) < _SHORTEST_AWARD_ID]
        if short:
            notes.append(
                f"{len(short)} older awards have numbers too short to search by, such as "
                f"{awards[short[0]]}. Their subawards are not included."
            )
        found = sorted({n for n in awards.values() if len(n) >= _SHORTEST_AWARD_ID})
        return found, set(awards), notes

    async def _counts(self, searches: Sequence[Json]) -> list[int]:
        counts = []
        for payload in await self._gather(
            [
                ("search/spending_by_award_count/", {"filters": f, "spending_level": "subawards"})
                for f in searches
            ]
        ):
            results = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(results, dict) or not {"subcontracts", "subgrants"} <= set(results):
                raise UpstreamError("USAspending did not give the number of subawards")
            counts.append(int(results["subcontracts"]) + int(results["subgrants"]))
        return counts

    async def _read_subs(
        self,
        searches: Sequence[Json],
        counts: Sequence[int],
        options: SubawardSearch,
        first: int,
        last: int,
    ) -> list[Json]:
        """The pages that hold rows first to last of each search, in one order."""
        column, down = _SORTS[options.sort], options.order == "desc"
        # Pages by name lose rows of equal names. Pages by date do not, so a whole list uses those.
        by_name = options.sort == "recipient" and first == 0 and last >= max(counts, default=0)
        rows: list[Json] = []
        for payload in await self._gather(
            [
                (
                    "search/spending_by_award/",
                    {
                        "filters": filters,
                        "fields": _SUB_FIELDS,
                        "limit": _PAGE,
                        "page": number + 1,
                        "sort": _SORTS["date"] if by_name else column,
                        "order": options.order,
                        "spending_level": "subawards",
                    },
                )
                for filters, size in zip(searches, counts, strict=True)
                for number in range(first // _PAGE, -(-min(last, size) // _PAGE))
            ]
        ):
            rows += _rows(payload, _SUB_FIELDS, "subaward list")
        expected = sum(min(-(-last // _PAGE) * _PAGE, size) for size in counts) - sum(
            min(first // _PAGE * _PAGE, size) for size in counts
        )
        if len(rows) < expected:
            raise UpstreamError(
                f"USAspending returned {len(rows)} of {expected} subawards. Try again"
            )
        if len(searches) > 1 or by_name:
            blank: Any = 0 if options.sort == "amount" else ""
            rows.sort(key=lambda row: row[column] or blank, reverse=down)
        return rows

    async def _sub_rows(
        self,
        searches: Sequence[Json],
        keep: Callable[[Json], bool] | None,
        options: SubawardSearch,
        read_all: int,
    ) -> _Found:
        """One window of subawards across several searches, without partial name matches."""
        counts = await self._counts(searches)
        listed, end = sum(counts), options.offset + options.limit
        if keep and listed <= read_all:
            rows = await self._read_subs(searches, counts, options, 0, listed) if listed else []
            rows = [row for row in rows if keep(row)]
            return _Found(rows[options.offset : end], len(rows), end < len(rows))
        if len(searches) > 1:
            if end > _READ_ALL:
                raise InvalidOptions(
                    f"This prime has too many subawards to page past {_READ_ALL:,}. Add an agency, "
                    "an industry or a shorter period"
                )
            rows = await self._read_subs(searches, counts, options, 0, end)
            rows = rows[options.offset : end]
        else:
            if end > _WINDOW:
                raise InvalidOptions(f"USAspending lists only the first {_WINDOW:,} rows")
            begin = options.offset // _PAGE * _PAGE
            rows = await self._read_subs(searches, counts, options, options.offset, end)
            rows = rows[options.offset - begin : end - begin]
        if keep is None:
            return _Found(rows, listed, end < listed)
        return _Found([row for row in rows if keep(row)], None, end < listed, listed)

    async def _match_subs(
        self,
        filters: Json,
        sub: _Company | None,
        prime: _Company | None,
        options: SubawardSearch,
        start: date,
    ) -> tuple[_Found, list[str]]:
        """Subawards of one or both companies, and what the search could not cover."""
        notes: list[str] = []
        named: Callable[[Json], bool] | None = None
        whole, read_all = True, _READ_ALL
        if sub:
            company = sub
            filters = {
                **filters,
                "recipient_search_text": [sub.identifier] if sub.identifier else [*sub.phrases],
            }
            if not sub.identifier:
                named = lambda row: company.named(row["Sub-Awardee Name"])  # noqa: E731
            if sub.word:
                # The rarest word finds every way to write the name, when few enough rows hold it.
                wide = {**filters, "recipient_search_text": [*sub.phrases, sub.word]}
                most = _READ_PAIR if prime else _READ_ALL
                whole = (await self._counts([wide]))[0] <= most
                filters = wide if whole else filters
            if not whole:
                notes.append(
                    f"Only these spellings of the subcontractor were searched: "
                    f"{', '.join(sub.phrases[:8])}. A name written another way is not counted."
                )
        searches = [filters]
        held: Callable[[Json], bool] | None = None
        if prime:
            counts = await self._counts(searches)
            if sub and sum(counts) <= _READ_PAIR:
                read_all = _READ_PAIR
                rows = await self._read_subs(searches, counts, options, 0, sum(counts))
                held, left_out = await self._held_by(prime, rows, filters, start)
            else:
                numbers, keys, left_out = await self._prime_awards(prime, filters, start)
                searches = [
                    {**filters, "award_ids": numbers[first : first + _IDS_PER_SEARCH]}
                    for first in range(0, len(numbers), _IDS_PER_SEARCH)
                ]
                held = lambda row: _is_prime(prime, row, keys)  # noqa: E731
            notes += left_out
            whole = whole and not left_out

        def test(name: Callable[[Json], bool] | None) -> Callable[[Json], bool] | None:
            checks = [check for check in (name, held) if check]
            return (lambda row: all(check(row) for check in checks)) if checks else None

        if not searches:
            return _Found([], 0, False), notes
        found = await self._sub_rows(searches, test(named), options, read_all)
        if sub and sub.word and whole and found.total == 0:
            words = _main_words(_core(sub.phrases[0]))
            found = await self._sub_rows(
                searches,
                test(lambda row: words <= set(_words(row["Sub-Awardee Name"]))),
                options,
                read_all,
            )
            if found.total:
                notes.append("No exact match. These names hold the same words.")
        if not whole:
            if found.at_most:
                notes.append(
                    "Companies whose name only contains these letters are left out, so a page can "
                    "hold fewer rows."
                )
            found.total = found.at_most = None
        return found, notes

    async def _held_by(
        self, prime: _Company, rows: Sequence[Json], filters: Json, start: date
    ) -> tuple[Callable[[Json], bool], list[str]]:
        """A test for the prime among rows already read. It needs no list of all its awards."""
        unsure = {
            str(row["Prime Award ID"])
            for row in rows
            if not prime.named(row["Prime Recipient Name"])
            and len(str(row["Prime Award ID"] or "")) >= _SHORTEST_AWARD_ID
        }
        numbers, keys = sorted(unsure), set()
        notes: list[str] = []
        for first in range(0, len(numbers), _IDS_PER_SEARCH):
            _, found, left_out = await self._prime_awards(
                prime, filters, start, numbers[first : first + _IDS_PER_SEARCH]
            )
            keys |= found
            notes += left_out
        return (
            lambda row: prime.named(row["Prime Recipient Name"]) or _is_prime(prime, row, keys),
            list(dict.fromkeys(notes)),
        )

    async def _subawards(self, options: SubawardSearch) -> AdapterResult:
        today = date.today()
        end = options.end_date or today
        default_start = _year_dates(_fiscal_year(end) - 3)[0]
        start = options.start_date or max(_FIRST_DAY, default_start)
        filters, agency = await self._filters(options, start, end, options.award_kind)
        if options.min_amount is not None or options.max_amount is not None:
            bounds = {"lower_bound": options.min_amount, "upper_bound": options.max_amount}
            filters["award_amounts"] = [{k: v for k, v in bounds.items() if v is not None}]
        sub = _company(options.recipient) if options.recipient else None
        prime = _company(options.prime) if options.prime else None
        notes = [company.note for company in (sub, prime) if company and company.note]
        sub = (await self._spelled(sub))[0] if sub else None
        prime = (await self._spelled(prime))[0] if prime else None
        role = options.agency_role
        found, limits = await self._match_subs(filters, sub, prime, options, start)
        if agency and role == "awarding" and not (found.rows or found.total or found.more):
            paid = {**filters, "agencies": _paid_by(agency)}
            again, paid_limits = await self._match_subs(paid, sub, prime, options, start)
            if again.rows or again.total:
                found, limits, role = again, paid_limits, "funding"
                notes.append(
                    f"No matching award was signed by {agency.label}. These subawards are on "
                    "awards it paid for that another agency signed."
                )
        notes += limits
        if found.at_most:
            notes.append(
                "The exact total is unknown. total_at_most also counts companies whose name only "
                "contains these letters, which are left out, so a page can hold fewer rows."
            )
        rows = await self._with_primes(found.rows, options.award_kind)
        for row in rows:
            owned = prime and prime.phrases and not prime.named(row["prime_recipient"])
            row["prime_matched_by"] = ("parent company" if owned else "name") if prime else None
        if any(row["prime_matched_by"] == "parent company" for row in rows):
            notes.append(
                "Primes marked parent company have another name. USAspending found them because "
                f"their award names {options.prime} as the parent."
            )
        if not rows and any(
            name and _split_state(name) for name in (options.recipient, options.prime)
        ):
            notes.append("Give the company name alone and put a subcontractor's state in state.")
        if not rows and options.offset and found.total != 0:
            notes.append("No row on this page. The list may end before this offset.")
        elif not rows:
            notes.append(
                "No subaward matches. Primes report only their direct subawards above a set size, "
                "and many reports are late or missing. Try an earlier start_date, another "
                "award_kind or the company's UEI."
            )
            notes += _department_note(agency)
        flagged = sum(row["amount_check"] is not None for row in rows)
        if flagged:
            notes.append(
                f"{flagged} amounts here look wrong. They are shown as reported, with the reason "
                "in amount_check."
            )
        if unchecked := sum(not (row["prime_award_amount"] or 0) > 0 for row in rows):
            notes.append(f"{unchecked} amounts could not be compared with their prime award.")
        if rows:
            notes.append(
                "The prime company reported these. One subaward can appear in several reports, so "
                "do not add the rows up. The industry and product code describe the prime award."
            )
            notes.append("A subcontractor's address can be a person's home.")
        data = {
            "subawards": rows,
            "count": len(rows),
            "total": found.total,
            "total_at_most": found.at_most,
            "period": _shown_period(start, end),
            "award_kind": options.award_kind,
            "agency": agency.label if agency else None,
            "agency_role": role if agency else None,
            "data_updated": await self._updated(),
            "notes": notes,
        }
        return self._result(
            data,
            "search/spending_by_award/",
            options.offset + options.limit if found.more else None,
            [_award(row) for row in rows],
        )

    async def _with_primes(self, rows: Sequence[Json], kind: str) -> list[Json]:
        """Add the size, dates and work of the prime award to each subaward."""
        groups = await self._codes(kind)
        numbers: defaultdict[int, set[str]] = defaultdict(set)
        for row in rows:
            number, key = str(row["Prime Award ID"] or ""), row["prime_award_generated_internal_id"]
            # An award search takes contracts and contract vehicles apart. Loans have no amount.
            if len(number) >= _SHORTEST_AWARD_ID and kind != "loans":
                numbers[int(str(key).startswith("CONT_IDV"))].add(number)
        answers = await self._gather(
            [
                (
                    "search/spending_by_award/",
                    {
                        "filters": {"award_type_codes": groups[group], "award_ids": sorted(ids)},
                        "fields": _PRIME_FIELDS,
                        "limit": _PAGE,
                        "page": 1,
                        "sort": "Award Amount",
                        "order": "desc",
                    },
                )
                for group, ids in numbers.items()
            ]
        )
        columns = [*_PRIME_FIELDS, "generated_internal_id"]
        primes = {
            row["generated_internal_id"]: row
            for payload in answers
            for row in _rows(payload, columns, "award list")
        }
        seen: Counter[str] = Counter()
        return [
            _subaward(row, primes.get(row["prime_award_generated_internal_id"] or ""), seen)
            for row in rows
        ]

    # Rankings

    async def _top(self, options: RecipientTop) -> AdapterResult:
        today = date.today()
        year = options.fiscal_year
        if not (year or options.start_date or options.end_date):
            year = _fiscal_year(today) - 1
        if year:
            start, end = _year_dates(year)
            end = min(end, today)
        else:
            end = options.end_date or today
            start = options.start_date or _year_dates(_fiscal_year(end))[0]
        filters, agency = await self._filters(options, start, end, options.award_kind)
        if options.business_type:
            filters["recipient_type_names"] = [_BUSINESS_TYPES[options.business_type]]
        role = options.agency_role
        notes = []
        rows, more = await self._ranking(filters, options)
        empty = not rows
        if empty and options.offset:
            start_over = options.model_copy(update={"offset": 0})
            empty = not (await self._ranking(filters, start_over))[0]
        if empty and agency and role == "awarding":
            paid = {**filters, "agencies": _paid_by(agency)}
            rows, more = await self._ranking(paid, options)
            if rows:
                role = "funding"
                notes.append(
                    f"No matching award was signed by {agency.label}. These are awards it paid for "
                    "that another agency signed."
                )
        shown = [
            {
                "rank": options.offset + place,
                "id": (row["recipient_id"] or f"unnamed-{options.offset + place}--")[:-2],
                "recipient_id": row["recipient_id"],
                "name": _text(row["name"]) or "Name not given",
                "uei": row["uei"],
                "duns": row["code"],
                "amount": _number(row["amount"]),
                "label": None if row["recipient_id"] else "Not one company",
                "link": _record_link(row["recipient_id"]),
            }
            for place, row in enumerate(rows, 1)
        ]
        if not shown and options.offset:
            notes.append("The list ends before this offset.")
        elif not shown:
            notes.append(
                "No award matches all of these filters in this period. Check the codes, widen the "
                "dates or drop a filter."
            )
            notes += _department_note(agency)
        else:
            notes.append(
                "Each row is one registration, so a large company can appear more than once. Look "
                "it up with recipients.get for its parent company."
            )
            notes.append(
                "Amounts are money promised in the period, less money taken back. They are not "
                "payments or revenue."
                + (
                    " Loans count the cost to the government."
                    if options.award_kind == "loans"
                    else ""
                )
            )
        if options.keyword:
            notes.append(
                f"Only awards whose text says {options.keyword} are counted. The real market is "
                "larger, because many awards describe the work in other words or only by code."
            )
        if agency and role == "awarding" and shown:
            notes.append(
                f"This counts awards signed by {agency.label}. Set agency_role to funding to count "
                "what it paid for, even when another agency signed."
            )
        if (
            (today - end).days < 90
            and options.award_kind == "contracts"
            and "Defense" in str(filters.get("agencies", "Defense"))
        ):
            notes.append("Defense contracts appear about 90 days late, so recent ones are missing.")
        if any(row["duns"] for row in shown):
            notes.append(_DUNS_NOTE)
        data = {
            "recipients": shown,
            "count": len(shown),
            "total": None,
            "period": {**_shown_period(start, end), "fiscal_year": year},
            "award_kind": options.award_kind,
            "agency": agency.label if agency else None,
            "agency_role": role if agency else None,
            "data_updated": await self._updated(),
            "notes": notes,
        }
        return self._result(
            data,
            "search/spending_by_category/recipient/",
            options.offset + len(shown) if more and shown else None,
            [_organization(row) for row in shown],
        )

    async def _ranking(self, filters: Json, options: RecipientTop) -> tuple[list[Json], bool]:
        first, end = options.offset // _PAGE, options.offset + options.limit
        answers = await self._gather(
            [
                (
                    "search/spending_by_category/recipient/",
                    {"filters": filters, "limit": _PAGE, "page": number + 1},
                )
                for number in range(first, -(-end // _PAGE))
            ]
        )
        columns = ("recipient_id", "name", "uei", "code", "amount")
        rows = [row for payload in answers for row in _rows(payload, columns, "ranking")]
        begin = first * _PAGE
        window = rows[options.offset - begin : end - begin]
        return window, len(rows) > end - begin or _has_next(answers[-1])

    def _result(
        self, data: Json, path: str, following: int | None, primitives: Sequence[Primitive]
    ) -> AdapterResult:
        """The answer, with a cursor when more rows follow and the next offset is allowed."""
        if following and following > _LAST_OFFSET:
            following = None
            data["notes"].append(
                f"More rows match, but only about the first {_WINDOW:,} can be listed. Add a "
                "filter or a shorter period to see the others."
            )
        return AdapterResult(
            data=cast(JsonValue, data),
            source_urls=[_API + path],
            page=Page(next_cursor=str(following) if following else None, total=data["total"]),
            primitives=list(primitives),
            license=self.descriptor.license,
            attribution=self.descriptor.attribution,
        )


def _paid(rows: Iterable[Json]) -> bool:
    return any((row["amount"] or 0) > 0 for row in rows)


def _is_prime(prime: _Company, row: Json, keys: set[str]) -> bool:
    """The award is on the prime's list, and its holder has the name or a parent with the name."""
    name = row["Prime Recipient Name"]
    listed = row["prime_award_generated_internal_id"] in keys
    return listed and bool(prime.identifier or prime.named(name) or prime.owned(name))


def _paid_by(agency: _Agency) -> list[Json]:
    return [{**entry, "type": "funding"} for entry in agency.filters]


def _department_note(agency: _Agency | None) -> list[str]:
    """Some agencies, such as the Veterans Health Administration, never appear on an award."""
    if agency is None:
        return []
    tops = sorted({top for entry in agency.filters if (top := entry.get("toptier_name"))})
    if tops in ([], [agency.label]):
        return []
    return [
        f"Awards of some agencies are recorded only under their department. For {agency.label}, "
        f"try agency {' or '.join(tops)}."
    ]


def _period(start: date, end: date) -> Json:
    return {"start_date": start.isoformat(), "end_date": end.isoformat()}


def _shown_period(start: date, end: date) -> Json:
    return {"start": start.isoformat(), "end": end.isoformat()}


def _has_next(payload: Any) -> bool:
    page = payload.get("page_metadata")
    if not isinstance(page, dict) or not isinstance(page.get("hasNext"), bool):
        raise UpstreamError("USAspending did not say whether more rows follow")
    return cast(bool, page["hasNext"])


def _agency_words(text: str) -> tuple[str, ...]:
    plain = re.sub(r"\bu\.\s?s\.?", " ", text.casefold())
    return tuple(word for word in _words(plain) if word not in _AGENCY_FILLER)


def _as_records(rows: Iterable[Json]) -> list[Json]:
    return [
        {
            "id": row["recipient_id"],
            "name": row["name"],
            "uei": row["uei"],
            "duns": row["code"],
            "recipient_level": row["recipient_id"][-1],
            "amount": row["amount"],
        }
        for row in rows
        if row["recipient_id"]
    ]


def _merge(rows: Iterable[Json], *, by_state: bool) -> list[Json]:
    """One row per registration, from its own record and its record as a parent company."""
    records: dict[str, Json] = {}
    for row in rows:
        record, level = row["id"][:-2], row["recipient_level"]
        entry = records.setdefault(
            record,
            {
                "id": record,
                "recipient_id": row["id"],
                "name": _text(row["name"]) or "Name not given",
                "uei": row["uei"],
                "duns": row["duns"],
                "own": {},
                "parent": None,
            },
        )
        if level == "P":
            entry["parent"], entry["recipient_id"] = _number(row["amount"]), row["id"]
        else:
            entry["own"][level] = _number(row["amount"])
    merged = []
    for entry in records.values():
        levels, parent = entry.pop("own"), entry.pop("parent")
        # In this list C holds only awards that name a parent and R only awards that name none.
        # The ranking by state gives the whole amount in one row.
        paid = [amount for amount in levels.values() if amount is not None]
        own = round(sum(paid), 2) if paid else None
        amounts = (
            {"amount_since_fiscal_year_2008": own}
            if by_state
            else {
                "is_parent": entry["recipient_id"].endswith("P"),
                "amount_last_12_months": own,
                "amount_last_12_months_as_parent": parent,
            }
        )
        link = _record_link(entry["recipient_id"])
        merged.append({**entry, **amounts, "link": link, "_sort": max(own or 0, parent or 0)})
    return merged


def _parents(profiles: Iterable[Json | None], record: str) -> list[Json]:
    found: dict[str, Json] = {}
    for profile in profiles:
        for parent in (profile or {}).get("parents") or []:
            key = parent.get("parent_id")
            if key and key[:-2] != record:
                found[key] = {
                    "recipient_id": key,
                    "name": _text(parent.get("parent_name")),
                    "uei": parent.get("parent_uei"),
                    "duns": parent.get("parent_duns"),
                    "link": _record_link(key),
                }
    return list(found.values())


def _totals(profile: Json | None) -> Json | None:
    if profile is None:
        return None
    return {
        "amount": _number(profile["total_transaction_amount"]),
        "transactions": profile.get("total_transactions"),
        "loan_face_value": _number(profile.get("total_face_value_loan_amount")),
        "loan_transactions": profile.get("total_face_value_loan_transactions"),
    }


def _no_company(query: str, in_state: bool) -> str:
    return (
        f"USAspending has no recipient named {query}"
        + (" in that state" if in_state else "")
        + ". It may hold no federal awards in its own name, use another registered name, or work "
        "only as a subcontractor, which subawards.search covers."
    )


def _subaward(row: Json, prime: Json | None, seen: Counter[str]) -> Json:
    shown: Json = {name: row[column] for column, name in _SUB_COLUMNS.items()}
    for name in ("recipient", "prime_recipient", "description"):
        shown[name] = _text(shown[name])
    amount = shown["amount"] = _number(shown["amount"])
    parts = ("prime_award_key", "subaward_number", "subaward_date", "amount", "recipient_uei")
    text = "|".join(str(shown[part]) for part in (*parts, "recipient", "description"))
    key = sha256(text.encode()).hexdigest()[:20]
    seen[key] += 1
    day = _day(shown["subaward_date"])
    value = _number(prime["Award Amount"]) if prime else None
    link = shown["prime_award_key"]
    naics, product, listing = (row[n] or {} for n in ("NAICS", "PSC", "Assistance Listing"))
    return {
        "id": key if seen[key] == 1 else f"{key}-{seen[key]}",
        **shown,
        "fiscal_year": _fiscal_year(day.date()) if day else None,
        "amount_check": _amount_check(amount, shown["subaward_number"], value),
        "recipient_address": _place(row["Sub-Recipient Location"] or {})[0],
        "work_place": _place(row["Sub-Award Primary Place of Performance"] or {})[0],
        "naics": naics.get("code"),
        "naics_name": naics.get("description"),
        "product_code": product.get("code"),
        "product_name": product.get("description"),
        "assistance_listing": listing.get("cfda_number"),
        "assistance_name": listing.get("cfda_program_title"),
        "prime_award_amount": value,
        "prime_award_description": _text(prime["Description"]) if prime else None,
        "prime_award_start": prime["Start Date"] if prime else None,
        "prime_award_end": prime["End Date"] if prime else None,
        "recipient_link": _record_link(shown["recipient_id"]),
        "prime_recipient_link": _record_link(shown["prime_recipient_id"]),
        "link": f"{_SITE}/award/{quote(link, safe='')}/" if link else None,
    }


def _identifiers(row: Json) -> dict[str, str]:
    names = ("recipient_id", "uei", "duns")
    return {name: str(row[name]) for name in names if row.get(name)}


def _organization(row: Json) -> Organization:
    skipped = {"id", "recipient_id", "name", "uei", "duns", "link", "state"}
    return Organization(
        id=row["id"],
        provider=UsaspendingRecipientsAdapter.provider_id,
        title=row["name"],
        name=row["name"],
        url=row["link"],
        location=row.get("state"),
        identifiers=_identifiers(row),
        attributes={key: value for key, value in row.items() if key not in skipped},
    )


def _award(row: Json) -> Award:
    names = (
        "recipient_uei",
        "recipient_id",
        "subaward_number",
        "prime_award_id",
        "prime_award_key",
        "prime_recipient_uei",
    )
    facts = (
        "subaward_type",
        "fiscal_year",
        "amount_check",
        "prime_recipient",
        "prime_award_amount",
        "awarding_sub_agency",
        "naics",
        "product_code",
        "assistance_listing",
        "recipient_link",
        "prime_recipient_link",
    )
    place = row["recipient_address"]
    name = row["recipient"] or "Name not given"
    return Award(
        id=row["id"],
        provider=UsaspendingRecipientsAdapter.provider_id,
        title=f"{name} for {row['prime_recipient'] or 'a prime not named'}",
        summary=row["description"],
        url=row["link"],
        recipient_name=name,
        recipient_location=", ".join(
            part for part in (place["city"], place["state"] or place["country"]) if part
        )
        or None,
        amount=row["amount"],
        currency="USD",
        awarding_agency=row["awarding_agency"],
        start_date=_day(row["subaward_date"]),
        identifiers={key: str(row[key]) for key in names if row[key]},
        attributes={key: row[key] for key in facts},
    )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [UsaspendingRecipientsAdapter(settings, http)]
