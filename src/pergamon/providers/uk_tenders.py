"""High-value UK public tenders, planned buying and contract awards from Find a Tender.

The site's open data service lists notices newest first, at most 100 a page. It has no word search.
Its ``stages`` filter leaves out about nine in ten notices, so it is never sent. A search therefore
reads every notice of a few days and filters here. One working day holds 500 to 600 notices, and
the site refuses a reader that goes too fast. So one call reads six or seven days, and each
answer says which days it read. ``published_to`` moves the window back.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
import unicodedata
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock
from difflib import get_close_matches
from functools import cache, lru_cache
from importlib import resources
from typing import Any, Literal, cast
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import PergamonError, ResourceNotFound, UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway, ensure_success, note_held
from pergamon.primitives import Award, Document, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import site_fields

_HOSTS = ("www.find-tender.service.gov.uk",)
_SITE = "https://www.find-tender.service.gov.uk"
_API = f"{_SITE}/api/1.0/ocdsReleasePackages"
_LONDON = ZoneInfo("Europe/London")
_PAGE_SIZE = 100
_WORKERS = 4
# The site publishes no limit. It has refused readers after 31 and after about 45 pages, and then
# asked for a wait of two minutes. A part of a window is started only if its usual pages still fit.
_PAGES_PER_SPELL = 28
_PAGES_PER_PART = 3
_SPELL_SECONDS = 120
_MAX_PAGES_PER_PART = 20
_MAX_PARTS_HELD = 90
_SETTLED_SECONDS = 43_200
_FRESH_SECONDS = 900
_SUMMARY_CHARS = 700
_USUAL_DAYS_OPEN = 35
_REGIONS = {
    "UKC": "North East England",
    "UKD": "North West England",
    "UKE": "Yorkshire and the Humber",
    "UKF": "East Midlands",
    "UKG": "West Midlands",
    "UKH": "East of England",
    "UKI": "London",
    "UKJ": "South East England",
    "UKK": "South West England",
    "UKL": "Wales",
    "UKM": "Scotland",
    "UKN": "Northern Ireland",
}
_ENGLAND = tuple(code for code in _REGIONS if code < "UKL")
_PLACES = _REGIONS | {"UK": "United Kingdom", "GG": "Guernsey", "IM": "Isle of Man", "JE": "Jersey"}
_COMPANY_WORDS = frozenset(
    "charity cic co company council inc incorporated limited llp ltd plc society trust "
    "university".split()
)
# Many councils are published as a borough or as the city and county of a place.
_COUNCIL_WORDS = frozenset("bc borough cbc cc council councils dc lb mbc rbc".split())
_NOT_COUNCILS = frozenset("academy college nhs police school university".split())
_SMALL_WORDS = frozenset({"and", "for", "in", "of", "the"})
_COMMON_WORDS = (
    _COMPANY_WORDS
    | _COUNCIL_WORDS
    | _SMALL_WORDS
    | frozenset("city county district group london royal services uk".split())
)
_FILLERS = _SMALL_WORDS | frozenset(
    "a an any contract contracts notice notices opportunities opportunity or provision service "
    "services supplier suppliers supply tender tenders to uk with".split()
)
_TYPES = {
    "planning": "Prior information notice",
    "tender": "Contract notice",
    "tenderUpdate": "Change or correction to a notice",
    "award": "Contract award notice",
}
_RESERVED = {
    "smeVcse": "small and medium firms, charities and social enterprises",
    "shelteredWorkshop": "supported employment providers",
    "publicServiceMissionOrganization": "public service mutuals",
}
_FEES = {
    "win": "the winner",
    "submission": "every bidder",
    "document": "whoever takes the documents",
}
_ENDED = ("cancelled", "terminated", "unsuccessful", "withdrawn")
_LICENSE = "Open Government Licence v3.0"
_ATTRIBUTION = (
    "Contains public sector information licensed under the Open Government Licence v3.0. "
    "Source: Find a Tender, Cabinet Office."
)
_CONTACT_LABEL = "A contact may be a named person. It is the contact published on this notice."
_PERSON_LABEL = "No company number is published. This supplier may be one person trading alone."
_NO_DEADLINE = "This notice states no deadline. See its changes and its page."
_TENDER_NOTE = (
    "Find a Tender carries higher-value contracts from the whole UK. Smaller ones in England are "
    "on Contracts Finder. value leaves out VAT where the notice gives both amounts. "
    "value_is_with_vat is true where the notice gives only the amount with VAT. Buyers often "
    "write 0 or 0.01 when they do not want to state a value."
)
_AWARD_NOTE = (
    "end_date is the end the notice gives. latest_end_date includes every extension the buyer may "
    "use. status pending means the contract was not signed yet. A framework value is a ceiling "
    "shared by its suppliers. Many award notices state no dates or no value. notices.get shows "
    "later changes and early endings of a contract."
)
_CONTRACT_NOTE = (
    "contracts shows what this notice says about a contract that was already won. Each change "
    "gives the new value and dates. The history names the winner when the award notice is there."
)

Json = dict[str, Any]
Stage = Literal["tender", "planned", "cancelled", "award", "other"]
_SCOPE = "Money is compared in the notice's own currency, almost always pounds."


class _Window(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=200,
        description=(
            "The product or service, such as cleaning, IT support or school catering. All words "
            "must appear in the notice. Put a comma or the word or between other ways to say it, "
            "such as cleaning, janitorial."
        ),
    )
    buyer: str | None = Field(
        default=None,
        min_length=2,
        max_length=150,
        description="The public body that buys, such as Leeds City Council, NHS England or MoD.",
    )
    cpv: str | None = Field(
        default=None,
        pattern=r"^\d{2,8}(-\d)?$",
        description=(
            "Procurement category code (CPV) or its first digits, such as 9091 for cleaning or "
            "72000000 for IT services."
        ),
    )
    region: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "Where the work is, such as London, Scotland, North West or the code UKM. The buyer's "
            "own region counts when a notice states none. A county such as Kent or a city works "
            "too. Any other town matches the buyer's town or the place the notice describes."
        ),
    )
    category: Literal["goods", "services", "works"] | None = Field(
        default=None, description="Kind of contract. works means building work."
    )
    min_value: float | None = Field(
        default=None, ge=0, le=1e12, description=f"Smallest contract value. {_SCOPE}"
    )
    max_value: float | None = Field(
        default=None, gt=0, le=1e12, description=f"Largest contract value. {_SCOPE}"
    )
    days: int = Field(
        default=7,
        ge=1,
        le=31,
        description=(
            "How many days of notices to look through. One call reads six or seven days. The "
            "oldest day may be cut, and then the answer says so and names the next day to ask for."
        ),
    )
    published_to: date | None = Field(
        default=None,
        description="Last day of the window, such as 2026-11-30. Leave out for today.",
    )
    limit: int = Field(default=10, ge=1, le=50, description="How many results to return.")
    offset: int = Field(
        default=0, ge=0, le=20_000, description="How many matching results to skip."
    )

    @field_validator("query")
    @classmethod
    def _has_topic(cls, value: str | None) -> str | None:
        if value and not _topics(value):
            raise ValueError("Name a product or service, such as cleaning. Leave out for all")
        return value

    @field_validator("published_to")
    @classmethod
    def _covered(cls, value: date | None) -> date | None:
        if value and not date(2021, 1, 1) <= value <= _now().date():
            raise ValueError("Use a day from 2021-01-01 to today")
        return value

    @model_validator(mode="after")
    def _ordered(self) -> _Window:
        if self.min_value and self.max_value and self.min_value > self.max_value:
            raise ValueError("min_value is larger than max_value")
        return self


class TenderSearch(_Window):
    stage: Literal["open", "planned", "all"] = Field(
        default="open",
        description=(
            "open means suppliers can bid now. planned means early market engagement, pipeline "
            "and planned procurement notices before a tender opens. all adds closed tenders."
        ),
    )
    closing_within_days: int | None = Field(
        default=None,
        ge=1,
        le=365,
        description=(
            "Only notices whose deadline is within this many days. Tenders usually stay open for "
            "about five weeks. So when published_to is left out, the window ends 35 days ago plus "
            "half this number, or today if that is sooner."
        ),
    )
    small_business: bool | None = Field(
        default=None,
        description=(
            "true for tenders the buyer marks as suitable for small businesses. false for the rest."
        ),
    )
    sort: Literal["best_match", "closing_first", "newest", "largest"] = Field(
        default="best_match",
        description="best_match puts query words in the title first, then the nearest deadline.",
    )


class AwardSearch(_Window):
    supplier: str | None = Field(
        default=None,
        min_length=2,
        max_length=150,
        description=(
            "The winner's name or Companies House number, such as Capita or 02081330. A number "
            "needs at least six digits."
        ),
    )
    ends_after: date | None = Field(
        default=None, description="Only contracts that end on or after this day."
    )
    ends_before: date | None = Field(
        default=None, description="Only contracts that end on or before this day."
    )
    sort: Literal["best_match", "newest", "largest", "ending_first"] = Field(
        default="best_match",
        description="best_match puts query words in the title first, then the newest notice.",
    )


class NoticeGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    notice: str = Field(
        min_length=5,
        max_length=300,
        description=(
            "A notice number such as 122418-2026 or 2026/S 000-122418, its page address, or a "
            "procurement number (ocid) such as ocds-h6vhtk-07d11f."
        ),
    )
    include_release: bool = Field(
        default=False,
        description="true adds the whole notice as published, which can be very long.",
    )

    @field_validator("notice")
    @classmethod
    def _known_shape(cls, value: str) -> str:
        value = re.sub(r"(20\d\d)/S 000-(\d{6})(?!\d)", r"\2-\1", value, flags=re.I)
        found = re.search(r"(?<!\d)\d{6}-20\d\d(?!\d)|ocds-h6vhtk-[0-9a-f]{6}\b", value.lower())
        if not found:
            raise ValueError("Use a number such as 122418-2026 or ocds-h6vhtk-07d11f")
        return found[0]


@dataclass(frozen=True, slots=True)
class _Notice:
    key: str
    ocid: str
    published: datetime
    stage: Stage
    correction: bool
    row: Json
    awards: tuple[Json, ...]
    contracts: tuple[Json, ...]
    ended: frozenset[str]
    title: frozenset[str]
    labels: frozenset[str]
    text: frozenset[str]


@dataclass(frozen=True, slots=True)
class _Part:
    """The notices of half a day, or of a weekend day, and when they were read."""

    notices: list[_Notice]
    source: str
    read_at: datetime
    keep_until: float


@dataclass(frozen=True, slots=True)
class _Reading:
    """The unbroken run of notices a call read, newest first, and why it stopped."""

    notices: list[_Notice]
    start: datetime
    end: datetime
    asked_start: datetime
    stopped: UpstreamError | None
    source: str

    @property
    def complete(self) -> bool:
        return self.start == self.asked_start


@dataclass(frozen=True, slots=True)
class _Hit:
    tier: int
    notice: _Notice
    row: Json


def _now() -> datetime:
    return datetime.now(_LONDON)


def _fold(value: str) -> str:
    # IT the service is told from it the word by its capitals.
    value = re.sub(r"\bI\.?T\b\.?", " ict ", value)
    plain = unicodedata.normalize("NFKD", value.casefold())
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return re.sub(r"['\u2019`]", "", plain).replace("&", " and ")


def _tokens(value: str) -> list[str]:
    return re.findall(r"[^\W_]+", _fold(value))


@lru_cache(maxsize=50_000)
def _stem(word: str) -> str:
    """Cleaning, cleaner and cleaners all become clean. Buses become bus, and wiring wire."""
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us")):
        if word.endswith("ies") and len(word) > 4:
            word = word[:-3] + "y"
        else:
            word = re.sub(r"((?:ss|x|ch|sh|[^aeof]us)e)?s$", lambda m: (m[1] or "")[:-1], word)
    if re.fullmatch(r"[^aeiou][aeiou][^aeiouwxy]ing", word):
        return word[:-3] + "e"
    if len(word) > 6 and word.endswith("ing"):
        word = word[:-3]
    while len(word) > 5 and word.endswith("er") and not word.endswith("eer"):
        word = word[:-2]
    return word[:-1] if len(word) > 4 and word.endswith("e") else word


def _stems(values: Iterable[object]) -> frozenset[str]:
    return frozenset(_stem(word) for value in values if value for word in _tokens(str(value)))


def _topics(query: str) -> list[frozenset[str]]:
    """The word sets a query accepts. A comma or the word or starts another one."""
    found = []
    for part in re.split(r",|\||(?i:\bor\b)", re.sub(r"(?i)\bopen (?=tender|contract)", "", query)):
        words = ["ict" if word == "it" else word for word in _tokens(part)]
        found.append(frozenset(_stem(word) for word in words if word not in _FILLERS))
    return [topic for topic in found if topic]


def _is_council(words: list[str]) -> bool:
    of_a_place = re.search(r"\b(city|county) of\b", " ".join(words))
    named = not _COUNCIL_WORDS.isdisjoint(words)
    return named or bool(of_a_place and _NOT_COUNCILS.isdisjoint(words))


def _same_name(wanted: str, names: Iterable[str]) -> bool:
    """Whether one name has the wanted words, starts the same when joined or has the initials."""
    words = [word for word in _tokens(wanted) if word not in _SMALL_WORDS]
    words = [word for word in words if word not in ("ltd", "limited", "plc")] or words
    joined = "".join(words)
    for name in names:
        have = _tokens(name)
        main = [word for word in have if word not in _SMALL_WORDS]
        initials = {"".join(w if w == "hm" else w[0] for w in part) for part in (have, main)}
        # One word must end where a word of the name ends, so Capita is not Capital.
        starts = {"".join(main[:count]) for count in range(1, len(main) + 1)}
        missing = set(words) - set(have)
        if words and (
            not missing
            or (len(words) > 1 and missing == {"council"} and _is_council(have))
            or (len(joined) > 4 and joined in starts)
            or (len(words) > 1 and len(joined) > 4 and "".join(main).startswith(joined))
            or (len(words) == 1 and len(joined) > 2 and joined in initials)
        ):
            return True
    return False


def _close_names(wanted: str, names: Iterable[str]) -> list[str]:
    """Up to three names that share telling words, or nearly do. Council is not a telling word."""
    joined: dict[str, str] = {}
    holding: dict[str, list[str]] = {}
    for name in names:
        words = [word for word in _tokens(name) if word not in _COMMON_WORDS]
        joined.setdefault("".join(words), name)
        for word in words:
            holding.setdefault(word, []).append(name)
    telling = [word for word in _tokens(wanted) if word not in _COMMON_WORDS]
    shared = Counter(
        name
        for word in telling
        for close in get_close_matches(word, holding, 3, 0.8)
        for name in holding[close]
    )
    whole = [joined[close] for close in get_close_matches("".join(telling), joined, 3, 0.8)]
    return _unique([*whole, *(name for name, _ in shared.most_common(3))])[:3]


@cache
def _areas() -> dict[frozenset[str], tuple[str, ...]]:
    """The words of regions, counties and some cities, each with its region codes."""
    path = resources.files("pergamon.data").joinpath("uk_tenders_places.json")
    found = {name: tuple(codes.split()) for name, codes in json.loads(path.read_text()).items()}
    found |= {name: (code,) for code, name in _PLACES.items()}
    found |= {"England": _ENGLAND, "NI": ("UKN",), "UK": ("UK",), "N Ireland": ("UKN",)}
    found |= dict.fromkeys(("Britain", "Great Britain", "GB"), (*_ENGLAND, "UKL", "UKM"))
    return {frozenset(_tokens(name)) - _SMALL_WORDS: codes for name, codes in found.items()}


def _phrase(place: str) -> str:
    """The words of a place in order, so West Midlands and Yorkshire is not West Yorkshire."""
    return f" {' '.join(word for word in _tokens(place) if word not in _SMALL_WORDS)} "


def _area(wanted: str) -> tuple[tuple[str, ...], bool]:
    """The region codes of a place, and whether a town of that name also counts."""
    if re.fullmatch(r"UK[A-Z0-9]{1,3}", wanted.upper()):
        return (wanted.upper(),), False
    words = frozenset(_tokens(wanted)) - _SMALL_WORDS
    codes = _areas().get(words)
    if not codes and words:  # North means the North East and the North West.
        names = {code: set(_tokens(name)) for code, name in _REGIONS.items()}
        codes = tuple(code for code, name in names.items() if words <= name)
    return codes or (), not codes or all(len(code) > 3 for code in codes)


def _when(value: object) -> datetime | None:
    try:
        found = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=_LONDON)


def _due(value: object) -> datetime | None:
    """A deadline that is only a day lasts until the end of that day."""
    found = _when(value)
    return found + timedelta(1) if found and len(str(value)) == 10 else found


def _day(value: object) -> str | None:
    return str(value)[:10] if _when(value) else None


def _text(value: object, limit: int | None = None) -> str | None:
    text = re.sub(r"[ \t]+", " ", value).strip() if isinstance(value, str) else ""
    if limit and len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + " ..."
    return text or None


def _number(value: object) -> float | None:
    """A published number. The service writes no limit as 1e9999, which is not a number."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return value


def _finite(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite(item) for item in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value


def _dict(value: object) -> Json:
    return value if isinstance(value, dict) else {}


def _dicts(value: object) -> list[Json]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _filled(facts: Json) -> Json:
    return {key: value for key, value in facts.items() if value not in (None, "", [], {})}


def _unique(values: Iterable[object]) -> list[str]:
    return list(dict.fromkeys(str(value) for value in values if value))


def _money(value: object) -> Json:
    amount = _dict(value)
    net, gross = _number(amount.get("amount")), _number(amount.get("amountGross"))
    return {
        "value": gross if net is None else net,
        "value_including_vat": gross,
        # One amount without its counterpart does not say that it leaves out VAT.
        "value_is_with_vat": None if gross is None else net is None,
        "currency": _text(amount.get("currency")),
    }


def _items(*holders: Json) -> tuple[list[str], list[str], list[str], list[str]]:
    """CPV codes, their names, region codes and described places of a tender, award or contract."""
    codes: list[Json] = []
    places: list[Json] = []
    described: list[object] = []
    for holder in holders:
        codes.append(_dict(holder.get("classification")))
        for item in _dicts(holder.get("items")):
            codes += [
                _dict(item.get("classification")),
                *_dicts(item.get("additionalClassifications")),
            ]
            places += _dicts(item.get("deliveryAddresses"))
            described.append(_text(_dict(item.get("deliveryLocation")).get("description")))
    return (
        _unique(code.get("id") for code in codes),
        _unique(code.get("description") for code in codes),
        _unique(place.get("region") or place.get("countryName") for place in places),
        _unique(described),
    )


def _place(codes: Iterable[str]) -> str | None:
    return ", ".join(_unique(_PLACES.get(code[:3], code) for code in codes)) or None


def _contact(party: Json) -> Json:
    contact = _dict(party.get("contactPoint"))
    return _filled({key: _text(contact.get(key)) for key in ("name", "email", "telephone", "url")})


def _words(value: object) -> str:
    """contractCompleted becomes contract completed."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(value)).lower()


def _organization(party: Json) -> Json:
    address, details = _dict(party.get("address")), _dict(party.get("details"))
    return {
        "name": _text(party.get("name")),
        "party_id": _text(party.get("id")),
        "street": _text(address.get("streetAddress")),
        "town": _text(address.get("locality")),
        "postcode": _text(address.get("postalCode")),
        "country": _text(address.get("countryName")),
        **site_fields(details.get("url"), party.get("name"), add_scheme=False),
        "contact": _contact(party),
    }


def _company_number(value: object) -> str:
    """Companies House numbers have eight characters, and people drop the first zeros."""
    number = re.sub(r"\W", "", str(value or "")).upper()
    return number.zfill(8) if number.isdigit() else number


def _supplier(named: Json, parties: dict[str, Json]) -> Json:
    party = parties.get(str(named.get("id")), {}) or named
    details = _dict(party.get("details"))
    numbers = [_dict(party.get("identifier")), *_dicts(party.get("additionalIdentifiers"))]
    company = next((n["id"] for n in numbers if n.get("scheme") == "GB-COH" and n.get("id")), None)
    charity = next((_text(n.get("id")) for n in numbers if n.get("scheme") == "GB-CHC"), None)
    facts = _organization(party) | {
        "company_number": _company_number(company) or None,
        "charity_number": charity,
        "size": {"sme": "small or medium"}.get(str(details.get("scale")), details.get("scale")),
        "charity_or_social_enterprise": details.get("vcse"),
        "ownership": _text(_dict(party.get("control")).get("description")),
    }
    known = company or charity or not _COMPANY_WORDS.isdisjoint(_tokens(str(facts["name"])))
    return _filled(facts | {"label": None if known else _PERSON_LABEL})


def _periods(*periods: object) -> Json:
    """Start and end from the first period that states an end, or else the first that is there."""
    known = [period for period in map(_dict, periods) if period]
    chosen = next((p for p in known if p.get("endDate")), known[0] if known else {})
    return {
        "start_date": _day(chosen.get("startDate")),
        "end_date": _day(chosen.get("endDate")),
        "latest_end_date": _day(chosen.get("maxExtentDate")),
        "length_in_days": _number(chosen.get("durationInDays")),
    }


def _lots(tender: Json) -> list[Json]:
    found = []
    for lot in _dicts(tender.get("lots")):
        criteria = _dict(lot.get("awardCriteria"))
        suitable = _dict(lot.get("suitability"))
        found.append(
            _filled(
                {
                    "lot": _text(lot.get("id")),
                    "title": _text(lot.get("title")),
                    "description": _text(lot.get("description")),
                    "status": _text(lot.get("status")),
                    **_money(lot.get("value")),
                    **_periods(lot.get("contractPeriod")),
                    "extension": _text(_dict(lot.get("renewal")).get("description")),
                    "options": _text(_dict(lot.get("options")).get("description")),
                    "suitable_for_small_business": suitable.get("sme"),
                    "suitable_for_charity": suitable.get("vcse"),
                    "award_criteria": [
                        _filled(
                            {
                                "name": _text(c.get("name")) or _text(c.get("type")),
                                "description": _text(c.get("description")),
                                "weights": [
                                    _number(n.get("number")) for n in _dicts(c.get("numbers"))
                                ],
                            }
                        )
                        for c in _dicts(criteria.get("criteria"))
                    ],
                    "award_criteria_text": _text(criteria.get("description"))
                    or _text(criteria.get("weightingDescription")),
                    "selection_criteria": _unique(
                        _text(c.get("description"))
                        for c in _dicts(_dict(lot.get("selectionCriteria")).get("criteria"))
                    ),
                }
            )
        )
    return found


def _changes(tender: Json) -> list[Json]:
    found: list[Json] = []
    for change in _dicts(tender.get("amendments")):
        found.append(_filled({"reason": _text(change.get("description"), _SUMMARY_CHARS)}))
        for part in _dicts(change.get("unstructuredChanges")):
            where, old, new = (_dict(part.get(key)) for key in ("where", "oldValue", "newValue"))
            found.append(
                _filled(
                    {
                        "section": _text(where.get("section")),
                        "field": _text(where.get("label")),
                        "old": _text(old.get("date") or old.get("text"), _SUMMARY_CHARS),
                        "new": _text(new.get("date") or new.get("text"), _SUMMARY_CHARS),
                    }
                )
            )
    return [change for change in found if change]


def _documents(release: Json) -> list[Json]:
    holders = [_dict(release.get("planning")), _dict(release.get("tender"))]
    holders += [*_dicts(release.get("awards")), *_dicts(release.get("contracts"))]
    return [doc for holder in holders for doc in _dicts(holder.get("documents"))]


def _notice_type(release: Json) -> tuple[str | None, str]:
    """UK4 and Tender notice, or only words for a notice under the rules before 2025."""
    for doc in _documents(release):
        if doc.get("id") == release["id"] and doc.get("noticeType"):
            name = str(doc.get("description") or doc["noticeType"])
            return str(doc["noticeType"]), name.removesuffix(" on Find a Tender")
    tag = str(release["tag"][0])
    return None, _TYPES.get(tag, _TYPES.get(tag.removesuffix("Update"), tag))


def _deadline(release: Json) -> tuple[str | None, str | None]:
    """The day a supplier must act by, and what for."""
    tender = _dict(release.get("tender"))
    bids = _dict(tender.get("tenderPeriod")).get("endDate")
    interest = tender.get("expressionOfInterestDeadline")
    engagement = [
        mark.get("dueDate")
        for mark in _dicts(_dict(release.get("planning")).get("milestones"))
        if mark.get("type") == "engagement"
    ]
    moved = [
        _dict(part.get("newValue")).get("date")
        for change in _dicts(tender.get("amendments"))
        for part in _dicts(change.get("unstructuredChanges"))
        if str(_dict(part.get("where")).get("section")).startswith("IV.2.2")
    ]
    options = [(interest, "request to take part"), (bids, "tender")]
    if "tender" not in release["tag"] and release["tag"][0].startswith("planning"):
        options = [(day, "market engagement") for day in engagement]
    options += [(day, "tender or request to take part") for day in moved]
    return next(((str(day), what) for day, what in options if _when(day)), (None, None))


def _awards(release: Json, facts: Json, parties: dict[str, Json]) -> Iterator[Json]:
    """One row for each contract won, with the notice facts and its own winner and dates."""
    tender = _dict(release.get("tender"))
    contracts = {contract.get("awardID"): contract for contract in _dicts(release.get("contracts"))}
    lots = {lot.get("id"): lot for lot in _dicts(tender.get("lots"))}
    bids = _dict(release.get("bids"))
    for award in _dicts(release.get("awards")):
        winners = [_supplier(named, parties) for named in _dicts(award.get("suppliers"))]
        if not winners:
            continue
        contract = _dict(contracts.get(award.get("id")))
        numbers = _unique(award.get("relatedLots") or [])
        lot = _dict(lots.get(numbers[0])) if numbers else {}
        codes, names, places, described = _items(award, contract)
        value = contract.get("value") or award.get("value")
        extension = _dict(contract.get("renewal")) or _dict(award.get("renewal"))
        options = _dict(contract.get("options")) or _dict(award.get("options"))
        signing = [m.get("dueDate") for m in _dicts(award.get("milestones"))]
        party_ids = {str(named.get("id")) for named in _dicts(award.get("suppliers"))}
        yield facts | {
            "award_id": _text(award.get("id")),
            "contract_title": _text(contract.get("title"))
            or _text(award.get("title"))
            or _text(lot.get("title")),
            "summary": facts["summary"] or _text(lot.get("description"), _SUMMARY_CHARS),
            "status": _text(contract.get("status")) or _text(award.get("status")),
            "lots": cast(JsonValue, numbers),
            "suppliers": winners,
            "supplier_count": len(winners),
            **_money(value),
            **_periods(
                contract.get("period"), award.get("contractPeriod"), lot.get("contractPeriod")
            ),
            "extension": _text(extension.get("description"), _SUMMARY_CHARS),
            "options": _text(options.get("description"), _SUMMARY_CHARS),
            "awarded_on": _day(award.get("date")),
            "signed_on": _day(contract.get("dateSigned")),
            "expected_signing_date": _day(signing[0]) if signing else None,
            "cpv_codes": codes or facts["cpv_codes"],
            "cpv_names": names or facts["cpv_names"],
            "region_codes": places or facts["region_codes"],
            "location": _place(places or facts["region_codes"]),
            "location_details": described or facts["location_details"],
            "category": _text(award.get("mainProcurementCategory")) or facts["category"],
            "bids_received": next(
                (
                    _number(count.get("value"))
                    for count in _dicts(bids.get("statistics"))
                    if count.get("measure") == "bids"
                    and count.get("relatedLot") in (None, *numbers)
                ),
                None,
            ),
            "other_bidders": _unique(
                firm.get("name")
                for bid in _dicts(bids.get("details"))
                if not numbers or set(numbers) & set(bid.get("relatedLots") or numbers)
                for firm in _dicts(bid.get("tenderers"))
                if str(firm.get("id")) not in party_ids
            ),
            "kpis": _unique(_text(k.get("title")) for k in _dicts(contract.get("agreedMetrics"))),
            "direct_award_reason": _text(tender.get("procurementMethodRationale"), _SUMMARY_CHARS),
            "above_threshold": contract.get("aboveThreshold", award.get("aboveThreshold")),
            "changes": _unique(
                _text(change.get("rationale") or change.get("description"), _SUMMARY_CHARS)
                for change in (
                    *_dicts(contract.get("amendments")),
                    *_dicts(award.get("amendments")),
                )
            ),
        }


def _contracts(release: Json) -> Iterator[Json]:
    """What a notice says about contracts already won: changes, an early end or performance."""
    for contract in _dicts(release.get("contracts")):
        run = _dict(contract.get("implementation"))
        final = _money(run.get("finalValue"))
        reasons = [
            _dict(contract.get("terminationRationaleClassification")),
            *_dicts(contract.get("terminationRationaleClassifications")),
        ]
        changes = [
            _filled(
                {
                    "stage": stage,
                    "date": _day(change.get("date")),
                    "reason": _text(change.get("rationale") or change.get("description")),
                    "legal_grounds": [
                        _words(ground.get("id"))
                        for ground in _dicts(change.get("rationaleClassifications"))
                    ],
                    "standstill": change.get("standstill"),
                    **_money(change.get("value")),
                    **_periods(change.get("period")),
                }
            )
            for stage, name in (("planned", "proposedAmendments"), ("made", "amendments"))
            for change in _dicts(contract.get(name))
        ]
        kpis = [
            _filled(
                {
                    "title": _text(kpi.get("title")),
                    "description": _text(kpi.get("description")),
                    "ratings": [
                        _filled(
                            {
                                "from": _day(_dict(seen.get("period")).get("startDate")),
                                "to": _day(_dict(seen.get("period")).get("endDate")),
                                "measured": _text(seen.get("measure")),
                                "rating": _text(
                                    _dict(seen.get("measureClassification")).get("description")
                                ),
                                "notes": _text(seen.get("notes")),
                            }
                        )
                        for seen in _dicts(kpi.get("observations"))
                    ],
                }
            )
            for kpi in _dicts(run.get("metrics"))
        ]
        failures = [
            _filled(
                {
                    "category": _text(failure.get("category")),
                    "requirement": _text(failure.get("requirement")),
                    "description": _text(failure.get("description")),
                    "from": _day(_dict(failure.get("period")).get("startDate")),
                    "to": _day(_dict(failure.get("period")).get("endDate")),
                    "suppliers": _unique(s.get("name") for s in _dicts(failure.get("suppliers"))),
                }
            )
            for failure in _dicts(run.get("performanceFailures"))
        ]
        facts = _filled(
            {
                "title": _text(contract.get("title")),
                "status": _text(contract.get("status")),
                "status_details": _text(contract.get("statusDetails")),
                "status_date": _day(contract.get("finalStatusDate")),
                **_money(contract.get("value")),
                **_periods(contract.get("period")),
                "changes": changes,
                "ended_on": _day(run.get("endDate")),
                "final_value": final["value"],
                "final_value_including_vat": final["value_including_vat"],
                "final_value_is_with_vat": final["value_is_with_vat"],
                "final_currency": final["currency"],
                "end_reasons": _unique(_words(x["id"]) for x in reasons if x.get("id")),
                "kpis": kpis,
                "performance_failures": failures,
            }
        )
        if facts:
            yield _filled({"award_id": _text(contract.get("awardID"))}) | facts


def _latest(contract: Json) -> Json:
    """The newest status, value and dates of a contract, short enough for a history row."""
    keep = (
        "award_id status value value_is_with_vat currency end_date latest_end_date ended_on "
        "final_value final_value_is_with_vat final_currency end_reasons"
    ).split()
    found: Json = {}
    for step in (contract, *contract.get("changes", [])):
        found |= {key: step[key] for key in keep if key in step}
    return found if found.keys() - {"award_id"} else {}


def _ended(release: Json) -> frozenset[str]:
    """The awards that a notice cancels, or whose contract it cancels or ends."""
    awards = {a.get("id") for a in _dicts(release.get("awards")) if a.get("status") in _ENDED}
    contracts = _dicts(release.get("contracts"))
    ended = {contract.get("awardID") for contract in contracts if contract.get("status") in _ENDED}
    return frozenset(str(award) for award in awards | ended if award)


def _reserved(tender: Json) -> Json:
    """Who may bid when a tender is not open to all."""
    rules = _dict(tender.get("otherRequirements"))
    place = _dict(rules.get("reservedParticipationLocation"))
    codes = _unique(_dict(place.get("gazetteer")).get("identifiers") or [])
    return {
        "reserved_for": [
            _RESERVED.get(str(group), _words(group))
            for group in rules.get("reservedParticipation") or []
        ],
        "reserved_location": _text(place.get("description"))
        or ", ".join("United Kingdom" if code == "K02000001" else code for code in codes),
    }


def _fees(tender: Json) -> list[Json]:
    """What bidders or the winner must pay."""
    found = []
    for fee in _dicts(tender.get("participationFees")):
        share = _dict(fee.get("relativeValue"))
        part = _number(share.get("proportion"))
        found.append(
            _filled(
                {
                    "paid_by": ", ".join(
                        _FEES.get(str(kind), _words(kind)) for kind in fee.get("type") or []
                    ),
                    "percent": None if part is None else round(part * 100, 4),
                    "percent_of": _text(share.get("monetaryValue")),
                    **_money(fee.get("value")),
                    "description": _text(fee.get("description"), 300),
                }
            )
        )
    return found


def _stage(tags: list[str], code: str | None) -> Stage:
    first = tags[0]
    if first == "tenderCancellation":
        return "cancelled"
    if "tender" in tags or first == "tenderUpdate":
        return "tender"
    if first in ("planning", "planningUpdate"):
        return "planned"
    # Dynamic market notices list approved suppliers. They have not won a contract.
    won = first in ("award", "awardUpdate") and code not in ("UK14", "UK15", "UK16")
    return "award" if won else "other"


def _notice(release: Json) -> _Notice:
    """The facts of one published notice. ``row`` suits a list, and long text is cut."""
    key, ocid, published = release.get("id"), release.get("ocid"), _when(release.get("date"))
    tags = release.get("tag")
    if not key or not ocid or not published or not isinstance(tags, list) or not tags:
        raise UpstreamError("Find a Tender sent a notice with no id, ocid, date or tag")
    tender, planning = _dict(release.get("tender")), _dict(release.get("planning"))
    all_parties = _dicts(release.get("parties"))
    parties = {str(party.get("id")): party for party in all_parties}
    named = _dict(release.get("buyer"))
    buyer = parties.get(str(named.get("id"))) or next(
        (p for p in all_parties if "buyer" in (p.get("roles") or [])), named
    )
    helpers = [
        _filled(_organization(p) | {"role": _text(p.get("roleDetails"))})
        for p in all_parties
        if p is not buyer
        and {"buyer", "procuringEntity", "processContactPoint"} & set(p.get("roles") or [])
    ]
    code, kind = _notice_type(release)
    codes, names, places, described = _items(tender)
    lots = _lots(tender)
    details = _dict(buyer.get("details"))
    office = _organization(buyer)
    stage = _stage(tags, code)
    deadline, deadline_for = _deadline(release)
    technique = _dict(tender.get("techniques"))
    framework = _dict(technique.get("frameworkAgreement"))
    changes = _changes(tender)
    marks = _dicts(planning.get("milestones"))
    title = _text(tender.get("title")) or f"Notice {key}"
    facts: Json = {
        "id": f"uk-find-a-tender:{key}",
        "upstream_id": str(key),
        "ocid": str(ocid),
        "reference": _text(tender.get("id")),
        "url": f"{_SITE}/Notice/{key}",
        "title": title,
        "notice_type": kind,
        "notice_code": code,
        "published_at": published.isoformat(),
        "summary": _text(tender.get("description"), _SUMMARY_CHARS),
        "organization": office["name"],
        "buyer_town": office["town"],
        "buyer_postcode": office["postcode"],
        "buyer_region": _text(_dict(buyer.get("address")).get("region")),
        "buyer_website": office["website"],
        "buyer_web_page": office["web_page"],
        "buyer_website_text": office["website_text"],
        "buyer_type": next(
            (_text(c.get("description")) for c in _dicts(details.get("classifications"))), None
        ),
        "buyer_id": office["party_id"],
        "buyer_contact": office["contact"],
        "other_buyers": helpers,
        "contact_label": _CONTACT_LABEL if office["contact"] else None,
        "category": _text(tender.get("mainProcurementCategory")),
        "cpv_codes": codes,
        "cpv_names": names,
        "region_codes": places,
        "location": _place(places),
        "location_details": described,
        "procedure": _text(tender.get("procurementMethodDetails")),
        "framework": bool(framework or technique.get("hasFrameworkAgreement")),
        "framework_ocids": _unique(
            process.get("identifier")
            for process in _dicts(release.get("relatedProcesses"))
            if "framework" in (process.get("relationship") or [])
        ),
    }
    ends = [lot["end_date"] for lot in lots if "end_date" in lot]
    starts = [lot["start_date"] for lot in lots if "start_date" in lot]
    last = [lot["latest_end_date"] for lot in lots if "latest_end_date" in lot]
    row = facts | {
        "stage": stage,
        "status": _text(tender.get("status")),
        "deadline": deadline,
        "deadline_for": deadline_for,
        "deadline_label": _NO_DEADLINE if stage == "tender" and not deadline else None,
        "questions_by": _text(_dict(tender.get("enquiryPeriod")).get("endDate")),
        **_money(tender.get("value")),
        "start_date": min(starts, default=None),
        "end_date": max(ends, default=None),
        "latest_end_date": max(last, default=None),
        "extension": _text(next((x["extension"] for x in lots if "extension" in x), None), 300),
        "lot_count": len(lots),
        "suitable_for_small_business": any(x.get("suitable_for_small_business") for x in lots)
        or None,
        "suitable_for_charity": any(x.get("suitable_for_charity") for x in lots) or None,
        **_reserved(tender),
        "participation_fees": _fees(tender),
        "how_to_apply": _text(tender.get("submissionMethodDetails"), _SUMMARY_CHARS),
        "award_expected_by": _day(_dict(tender.get("awardPeriod")).get("endDate")),
        "tender_expected_on": _day(_dict(tender.get("communication")).get("futureNoticeDate")),
        "planned_bid_deadline": _day(_dict(tender.get("tenderPeriod")).get("endDate"))
        if stage == "planned"
        else None,
        "market_engagement": _text(marks[0].get("description"), _SUMMARY_CHARS) if marks else None,
        "tender_again_on": [
            _day(when.get("startDate"))
            for when in _dicts(_dict(tender.get("recurrence")).get("dates"))
        ],
        "changes": changes,
    }
    awards = tuple(_awards(release, facts, parties))
    return _Notice(
        key=str(key),
        ocid=str(ocid),
        published=published,
        stage=stage,
        # A correction under the old rules repeats the title and lists only what changed.
        correction=stage == "tender" and not tender.get("status"),
        row=row,
        awards=awards,
        contracts=() if stage == "award" else tuple(_contracts(release)),
        ended=_ended(release),
        title=_stems([title]),
        labels=_stems(
            [*names, *(lot.get("title") for lot in lots)]
            + [
                value
                for award in awards
                for value in (award["contract_title"], *award["cpv_names"])
            ]
        ),
        text=_stems([tender.get("description"), *(lot.get("description") for lot in lots)]),
    )


def _parts(end_day: date, days: int, now: datetime) -> list[tuple[datetime, datetime]]:
    """Halves of each working day and whole weekend days, newest first."""
    found = []
    for back in range(days):
        day = end_day - timedelta(back)
        halves = [clock(13), clock(0)] if day.weekday() < 5 else [clock(0)]
        end = clock(23, 59, 59)
        for start in halves:
            part = (
                datetime.combine(day, start, _LONDON),
                datetime.combine(day, end, _LONDON),
            )
            if part[0] <= now:
                found.append(part)
            end = clock(12, 59, 59)
    return found


def _show(moment: datetime) -> str:
    return f"{moment.day} {moment:%B %Y %H:%M}"


class UkTendersAdapter(SourceAdapter):
    provider_id = "uk-find-a-tender"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        self._held: dict[str, _Part] = {}
        self._reading = asyncio.Lock()
        self._asked: deque[float] = deque()
        self._booked = 0
        self._part_done = asyncio.Event()
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Find a Tender (UK)",
            description=(
                "High-value UK public tenders, planned procurements and contract awards, with "
                "buyer contacts, deadlines, values, winners and contract end dates. Notices since "
                "2021, read a few days at a time."
            ),
            homepage=_SITE,
            license=_LICENSE,
            attribution=_ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="tenders.search",
                    summary=(
                        "Which UK public tenders are open for my product or service, when do they "
                        "close, what are they worth and who is the buyer contact? Also planned "
                        "tenders and early market engagement."
                    ),
                    input_model=TenderSearch,
                ),
                CapabilityDescriptor(
                    id="awards.search",
                    summary=(
                        "Who won UK public contracts for this service or from this buyer, for how "
                        "much, and when does the contract end?"
                    ),
                    input_model=AwardSearch,
                ),
                CapabilityDescriptor(
                    id="notices.get",
                    summary=(
                        "Show one UK tender or award notice in full, with buyer contact, lots, "
                        "documents, winners and every later change or award."
                    ),
                    input_model=NoticeGet,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"tenders.search", "awards.search", "notices.get"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, TenderSearch):
            return await self._search_tenders(options)
        if isinstance(options, AwardSearch):
            return await self._search_awards(options)
        return await self._get(cast(NoticeGet, options))

    async def _releases(
        self, path: str = "", params: dict[str, str | int | float | bool | None] | None = None
    ) -> tuple[list[Json], str | None, str]:
        """One page of notices, the cursor of the next page and the address read."""
        self._asked.append(time.monotonic())
        result = await self._http.get(
            _API + path,
            allowed_hosts=_HOSTS,
            params=params,
            headers={"Accept": "application/json"},
        )
        if result.status_code == 404 and path:
            raise ResourceNotFound(f"Find a Tender has no notice or procurement {path[1:]}")
        ensure_success(result, provider="Find a Tender")
        payload = _dict(result.json())
        releases = payload.get("releases")
        if not isinstance(releases, list):
            raise UpstreamError("Find a Tender sent no list of notices")
        following = _dict(payload.get("links")).get("next")
        cursor = parse_qs(urlsplit(str(following)).query).get("cursor") if following else None
        if following and not cursor:
            raise UpstreamError("Find a Tender sent a next page with no cursor")
        notices = _dicts(releases)
        parts = {"tender", "planning", "awards", "contracts"}
        if len(notices) < len(releases) or (notices and not any(parts & {*n} for n in notices)):
            raise UpstreamError(
                "Find a Tender sent notices that could not be read, so this is not evidence that "
                "none exist"
            )
        return notices, cursor[0] if cursor else None, result.url

    async def _read_part(self, start: datetime, end: datetime) -> tuple[list[_Notice], str]:
        params: dict[str, str | int | float | bool | None] = {
            "limit": _PAGE_SIZE,
            "updatedFrom": f"{start:%Y-%m-%dT%H:%M:%S}",
            "updatedTo": f"{end:%Y-%m-%dT%H:%M:%S}",
        }
        found: dict[str, _Notice] = {}  # The service lists a few notices twice.
        source = ""
        booked = _PAGES_PER_PART
        self._booked += booked
        try:
            for _ in range(_MAX_PAGES_PER_PART):
                if booked:
                    booked -= 1
                    self._booked -= 1
                releases, cursor, url = await self._releases(params=params)
                source = source or url
                for release in releases:
                    notice = _notice(release)
                    found.setdefault(notice.key, notice)
                if not cursor:
                    return list(found.values()), source
                if cursor == params.get("cursor"):
                    break
                params = params | {"cursor": cursor}
        finally:
            self._booked -= booked
            self._part_done.set()
        raise UpstreamError(f"Find a Tender did not finish the list for {_show(start)}")

    def _pages_left(self) -> int:
        """Pages this spell can still ask for, without those that running parts will ask for."""
        while self._asked and self._asked[0] < time.monotonic() - _SPELL_SECONDS:
            self._asked.popleft()
        return _PAGES_PER_SPELL - len(self._asked) - self._booked

    async def _part(self, start: datetime, end: datetime) -> _Part:
        """One part of a window, from memory or from the site."""
        name = start.isoformat()
        kept = self._held.get(name)
        if kept and kept.keep_until > time.monotonic():
            note_held(kept.read_at)
            return kept
        while self._pages_left() < _PAGES_PER_PART and self._booked:
            self._part_done.clear()  # A running part may need fewer pages than usual.
            await self._part_done.wait()
        if self._pages_left() < _PAGES_PER_PART:
            raise UpstreamRateLimited(
                "Find a Tender limits how fast it can be read. Try again in two minutes.",
                retry_after=_SPELL_SECONDS,
            )
        read_at = _now()
        try:
            notices, source = await self._read_part(start, end)
        except UpstreamRateLimited:  # Ask for nothing more until the wait is over.
            self._asked.extend([time.monotonic()] * _PAGES_PER_SPELL)
            raise
        settled = end < read_at - timedelta(hours=1)
        keep = _SETTLED_SECONDS if settled else _FRESH_SECONDS
        self._held[name] = _Part(notices, source, read_at, time.monotonic() + keep)
        return self._held[name]

    async def _read(self, options: _Window, end_day: date) -> _Reading:
        """Read a window newest first. Stop before the site's limit and keep the unbroken run."""
        parts = _parts(end_day, options.days, _now())
        waiting = iter(enumerate(parts))
        done: dict[int, _Part] = {}
        stopped: UpstreamError | None = None

        async def work() -> None:
            nonlocal stopped
            for at, (start, end) in waiting:
                if stopped:
                    return
                try:
                    done[at] = await self._part(start, end)
                except UpstreamError as error:
                    stopped = error

        async with self._reading:  # Searches that arrive together share one read.
            while len(self._held) > _MAX_PARTS_HELD:
                del self._held[next(iter(self._held))]
            await asyncio.gather(*(work() for _ in range(_WORKERS)))
        run = 0
        while run in done:
            run += 1
        if not run:
            raise stopped or UpstreamError("Find a Tender sent nothing for this window")
        return _Reading(
            notices=[notice for at in range(run) for notice in done[at].notices],
            start=parts[run - 1][0],
            end=min(parts[0][1], done[0].read_at),
            asked_start=parts[-1][0],
            stopped=stopped,
            source=done[0].source,
        )

    def _coverage(self, reading: _Reading, options: _Window) -> tuple[Json, list[str]]:
        read = (reading.end - reading.start).total_seconds() / 86_400
        asked = (reading.end - reading.asked_start).total_seconds() / 86_400
        share = 100 if reading.complete else min(99, round(100 * read / asked))
        notes = [
            f"Read all {len(reading.notices):,} notices published from {_show(reading.start)} to "
            f"{_show(reading.end)}, London time."
        ]
        # A day cut at noon is read again, so no notice falls between two windows.
        earlier = reading.start.date()
        if reading.complete or reading.start.hour == 0:
            earlier -= timedelta(1)
        if not reading.complete:
            slow = isinstance(reading.stopped, UpstreamRateLimited)
            why = (
                "the site limits how fast it can be read"
                if slow
                else f"the site failed: {reading.stopped}"
            )
            notes.append(
                f"This is {share} percent of the {options.days} days asked, because {why}. Matches "
                f"from the other days are missing. After two minutes, set published_to to "
                f"{earlier} for them. A server that keeps running reads further when the search "
                "is repeated."
            )
        else:
            notes.append(
                f"Notices from other days are not in this answer. Set published_to to {earlier} "
                "for earlier ones."
            )
        window = {
            "from": reading.start.isoformat(),
            "to": reading.end.isoformat(),
            "asked_from": reading.asked_start.isoformat(),
            "complete": reading.complete,
            "percent_read": share,
            "notices_read": len(reading.notices),
            "next_published_to": earlier.isoformat(),
        }
        return window, notes

    @staticmethod
    def _tier(options: _Window, notice: _Notice) -> int | None:
        """0 for the title, 1 for the category or a lot title, 2 for the description."""
        if not options.query:
            return 0
        labels = notice.title | notice.labels
        fields = enumerate((notice.title, labels, labels | notice.text))
        topics = _topics(options.query)
        return min((at for at, words in fields for t in topics if t <= words), default=None)

    def _filter(
        self, options: _Window, found: Iterable[tuple[_Notice, Json]], missed: Counter[str]
    ) -> list[_Hit]:
        """Apply the shared filters. ``missed`` counts what was left out for want of a fact."""
        cpv = (options.cpv or "").split("-")[0]
        cpv = cpv[:2] + cpv[2:].rstrip("0")
        least, most = options.min_value or 0, options.max_value or math.inf
        areas, town = _area(options.region) if options.region else ((), False)
        place = _phrase(options.region or "")
        hits = []
        for notice, row in found:
            tier = self._tier(options, notice)
            buyers = [str(row["organization"]), *(str(b.get("name")) for b in row["other_buyers"])]
            if (
                tier is None
                or (options.buyer and not _same_name(options.buyer, buyers))
                or (options.category and row["category"] != options.category)
            ):
                continue
            lacks = ""
            if cpv and not any(code.startswith(cpv) for code in row["cpv_codes"]):
                if row["cpv_codes"]:
                    continue
                lacks = "category code"
            if options.region and areas != ("UK",):
                places = row["region_codes"] or _unique([row["buyer_region"]])
                named = (row["buyer_town"], *row["location_details"]) if town else ()
                if not any(code.startswith(areas) for code in places) and not any(
                    place in _phrase(str(name)) for name in named if name
                ):
                    # A notice for the whole UK or a whole region may or may not cover the place.
                    if not any(area.startswith(c) for area in areas or ("UK",) for c in places):
                        continue
                    lacks = "region as narrow as the one asked"
            if options.min_value or options.max_value:
                if (row["value"] or 0) <= 1:  # Buyers write 0 or 1 to say nothing.
                    lacks = "value"
                elif not least <= row["value"] <= most:
                    continue
            if lacks:
                missed[lacks] += 1
            else:
                hits.append(_Hit(tier, notice, row))
        return hits

    @staticmethod
    def _tenders(reading: _Reading) -> tuple[list[_Notice], list[_Notice], list[_Notice]]:
        """The newest notice of each procurement, those awarded or cancelled since, and corrections
        of an unknown notice. Such a correction often reports an award, so it is no open tender."""
        newest: dict[str, _Notice] = {}
        ended: list[_Notice] = []
        for notice in reversed(reading.notices):
            older = newest.get(notice.ocid)
            if notice.stage in ("cancelled", "award"):
                ended += [older] if older else []
                newest.pop(notice.ocid, None)
            elif notice.stage in ("tender", "planned"):
                if older and notice.correction:
                    blank: tuple[object, ...] = (None, "", [], {}, False, 0)
                    known = {k: v for k, v in notice.row.items() if v not in blank}
                    row = older.row | known
                    row["deadline_label"] = None if row["deadline"] else _NO_DEADLINE
                    notice = replace(older, key=notice.key, published=notice.published, row=row)
                if older:
                    earlier = [*older.row.get("earlier_notices", []), older.key]
                    notice = replace(notice, row=notice.row | {"earlier_notices": earlier})
                newest[notice.ocid] = notice
        lone = [n for n in newest.values() if n.correction and not n.row["deadline"]]
        kept = [n for n in newest.values() if not n.correction or n.row["deadline"]]
        return kept[::-1], [n for n in ended if not n.correction or n.row["deadline"]], lone

    async def _search_tenders(self, options: TenderSearch) -> AdapterResult:
        now = _now()
        end_day = options.published_to or now.date()
        shifted = 0
        if options.closing_within_days and not options.published_to and options.stage == "open":
            shifted = max(0, _USUAL_DAYS_OPEN - options.closing_within_days // 2)
            end_day -= timedelta(shifted)
        reading = await self._read(options, end_day)

        def wanted(notices: Iterable[_Notice]) -> list[tuple[_Notice, Json]]:
            small = options.small_business
            planned = options.stage == "planned"
            return [
                (n, n.row)
                for n in notices
                if (options.stage == "all" or (n.stage == "planned") == planned)
                and (small is None or bool(n.row["suitable_for_small_business"]) == small)
            ]

        notices, stopped, lone = self._tenders(reading)
        ready: list[tuple[_Notice, Json]] = []
        over: list[tuple[_Notice, Json]] = []
        for notice, row in wanted(notices):
            due = _due(row["deadline"])
            past = options.stage == "open" and due and due < now
            (over if past else ready).append((notice, row))
        missed: Counter[str] = Counter()
        hits = self._filter(options, ready, missed)
        closed = len(self._filter(options, over, Counter()))
        ended = len(self._filter(options, wanted(stopped), Counter()))
        unknown = len(self._filter(options, wanted(lone), Counter()))
        if options.closing_within_days:
            last = now + timedelta(options.closing_within_days)
            dated = [(hit, _due(hit.row["deadline"])) for hit in hits]
            missed["deadline"] = sum(due is None for _, due in dated)
            hits = [hit for hit, due in dated if due and now <= due <= last]
        far = datetime.max.replace(tzinfo=UTC)

        def closing(hit: _Hit) -> datetime:
            due = _due(hit.row["deadline"])
            return due if due and due >= now else far

        order: dict[str, Callable[[_Hit], Any]] = {
            "best_match": lambda hit: (hit.tier, closing(hit)),
            "closing_first": closing,
            "newest": lambda hit: -hit.notice.published.timestamp(),
            "largest": lambda hit: -(hit.row["value"] or 0),
        }
        hits.sort(key=order[options.sort])
        notes = []
        if shifted:
            later = min(end_day + timedelta(options.days), now.date())
            notes.append(
                f"The window ends {shifted} day{'s' if shifted > 1 else ''} ago because tenders "
                "usually stay open for about five weeks. A week of notices holds less than a third "
                f"of the tenders that close this soon. Set published_to to {later} for later "
                "notices or to an earlier day for older ones."
            )
        if closed:
            notes.append(f"Matching tenders that have closed and are left out: {closed}.")
        if ended:
            notes.append(
                "Matching tenders left out because a later notice awarded or cancelled them: "
                f"{ended}."
            )
        if unknown:
            notes.append(
                "Matching corrections left out because this window does not hold the tender they "
                f"correct and they give no new deadline: {unknown}. Many of them report an award."
            )
        return self._answer(options, reading, hits, missed, notes, _TENDER_NOTE)

    async def _search_awards(self, options: AwardSearch) -> AdapterResult:
        reading = await self._read(options, options.published_to or _now().date())
        newest: dict[object, tuple[_Notice, Json]] = {}
        stopped: dict[object, tuple[_Notice, Json]] = {}
        ended: set[tuple[str, str]] = set()
        for notice in reading.notices:  # Newest first, so a later notice of a contract stays.
            for row in notice.awards if notice.stage == "award" else ():
                winners = frozenset(s.get("party_id") or s.get("name") for s in row["suppliers"])
                same = (notice.ocid, row["award_id"], tuple(row["lots"]), winners)
                over = (notice.ocid, row["award_id"]) in ended and same not in newest
                (stopped if over else newest).setdefault(same, (notice, row))
            ended |= {(notice.ocid, award) for award in notice.ended}
        found, gone = list(newest.values()), list(stopped.values())
        if options.supplier:
            found, gone = (self._won_by(options.supplier, group) for group in (found, gone))
        missed: Counter[str] = Counter()
        hits = self._filter(options, found, missed)
        notes = []
        if left := len(self._filter(options, gone, Counter())):
            notes.append(
                "Matching contracts left out because a later notice cancelled or ended them: "
                f"{left}."
            )
        if options.ends_after or options.ends_before:
            missed["end date"] = sum(hit.row["end_date"] is None for hit in hits)
            low, high = str(options.ends_after or ""), str(options.ends_before or "9")
            hits = [hit for hit in hits if low <= (hit.row["end_date"] or "~") <= high]
        order: dict[str, Callable[[_Hit], Any]] = {
            "best_match": lambda hit: (hit.tier, -hit.notice.published.timestamp()),
            "newest": lambda hit: -hit.notice.published.timestamp(),
            "largest": lambda hit: -(hit.row["value"] or 0),
            "ending_first": lambda hit: hit.row["end_date"] or "9",
        }
        hits.sort(key=order[options.sort])
        return self._answer(options, reading, hits, missed, notes, _AWARD_NOTE)

    @staticmethod
    def _won_by(wanted: str, found: list[tuple[_Notice, Json]]) -> list[tuple[_Notice, Json]]:
        """Contracts the supplier won. It comes first in the list of a framework's suppliers."""
        number = _company_number(wanted)
        numbered = re.fullmatch(r"[A-Z]{0,2}\d{6,8}", re.sub(r"\W", "", wanted).upper())
        won = []
        for notice, row in found:
            mine = [
                supplier
                for supplier in row["suppliers"]
                if (
                    supplier.get("company_number") == number
                    if numbered
                    else _same_name(wanted, [str(supplier.get("name"))])
                )
            ]
            if mine:
                others = [supplier for supplier in row["suppliers"] if supplier not in mine]
                won.append((notice, row | {"suppliers": [*mine, *others]}))
        return won

    def _answer(
        self,
        options: _Window,
        reading: _Reading,
        hits: list[_Hit],
        missed: Counter[str],
        notes: list[str],
        base: str,
    ) -> AdapterResult:
        window, coverage = self._coverage(reading, options)
        for fact, count in (+missed).items():
            notes.append(f"Left out because the notice states no {fact}: {count}.")
        if options.region and not _area(options.region)[0]:
            notes.append(
                f"{options.region} is not a region or county known here, so it was compared only "
                "with towns and described places. A county, a region name or a code such as UKJ4 "
                "finds more."
            )
        if hits and reading.end < _now() - timedelta(1):
            notes.append(
                "A change or cancellation after this window does not show here. Check a result "
                "with notices.get before you act."
            )
        if not hits:
            notes.insert(0, "Nothing in this window matches. It does not mean there is none.")
            notes += self._near(options, reading)
        shown = hits[options.offset : options.offset + options.limit]
        if hits and not shown:
            notes.append(f"offset is past the last of {len(hits):,} matches.")
        rows = []
        for hit in shown:
            row = _filled(hit.row)
            if len(row.get("suppliers", [])) > 10:
                row["suppliers"] = row["suppliers"][:10]
                row["suppliers_label"] = "Only the first 10 are shown. notices.get lists all."
            if options.query:
                row["matched_in"] = ("title", "category", "description")[hit.tier]
            rows.append(row)
        after = options.offset + len(shown)
        more = str(after) if shown and after < len(hits) else None
        data: Json = {
            "records": rows,
            "count": len(rows),
            "total": len(hits),
            "window": window,
            "top_buyers": self._ranked(hit.row["organization"] for hit in hits),
        }
        if isinstance(options, AwardSearch):
            data["top_suppliers"] = self._ranked(
                supplier.get("name") for hit in hits for supplier in hit.row["suppliers"]
            )
        data["notes"] = [*coverage, *notes, base]
        return AdapterResult(
            data=data,
            source_urls=[reading.source],
            page=Page(next_cursor=more, total=len(hits)),
            cache_ttl_seconds=None if reading.complete else 60,
            partial=not reading.complete,
            primitives=[
                self._award(row) if isinstance(options, AwardSearch) else self._document(row)
                for row in rows
            ],
        )

    @staticmethod
    def _ranked(names: Iterable[object]) -> list[Json]:
        spelled: dict[tuple[str, ...], str] = {}
        counts: Counter[tuple[str, ...]] = Counter()
        for name in filter(None, names):
            key = tuple(_tokens(str(name)))
            spelled.setdefault(key, str(name))
            counts[key] += 1
        return [{"name": spelled[key], "count": n} for key, n in counts.most_common(10)]

    @staticmethod
    def _near(options: _Window, reading: _Reading) -> list[str]:
        """Close spellings of a buyer or supplier that the window does have."""
        notes = []
        asked = {
            "buyer": (options.buyer, (n.row["organization"] for n in reading.notices)),
            "supplier": (
                getattr(options, "supplier", None),
                (s.get("name") for n in reading.notices for a in n.awards for s in a["suppliers"]),
            ),
        }
        for kind, (wanted, names) in asked.items():
            if not wanted:
                continue
            known = {str(name).casefold(): str(name) for name in names if name}
            if any(_same_name(wanted, [name]) for name in known.values()):
                notes.append(f"The window has notices for {kind} {wanted}, but none that fit.")
            elif close := _close_names(wanted, known.values()):
                listed = ", ".join(close)
                notes.append(f"No {kind} in the window is named {wanted}. Close ones: {listed}.")
            else:
                notes.append(f"No {kind} in the window is named {wanted}.")
        return notes

    async def _get(self, options: NoticeGet) -> AdapterResult:
        releases, _, source = await self._releases(f"/{options.notice}")
        sources = [source]
        if not releases:
            raise ResourceNotFound(f"Find a Tender has no notice {options.notice}")
        chosen = max(releases, key=lambda release: str(_when(release.get("date"))))
        notice = _notice(chosen)
        unread = ""
        if options.notice != notice.ocid:
            # The notice is read already. Without its family only its place among them is unknown.
            try:
                releases, _, source = await self._releases(f"/{notice.ocid}")
                if not releases:
                    raise UpstreamError("Find a Tender listed no notice of this procurement")
                sources.append(source)
            except PergamonError as error:
                unread = error.code
        family = {n.key: n for n in map(_notice, releases)} | {notice.key: notice}
        history = sorted(family.values(), key=lambda n: n.published, reverse=True)
        tender = _dict(chosen.get("tender"))
        row = notice.row | {"summary": _text(tender.get("description"))}
        data: Json = {
            "notice": _filled(row),
            "additional_information": _text(chosen.get("description")),
            "lots": _lots(tender),
            "contracts": list(notice.contracts),
            "supplier_changes": [
                {"change": "removed" if "removedSupplier" in roles else "added"}
                | _supplier(party, {})
                for party in _dicts(chosen.get("parties"))
                for roles in [party.get("roles") or []]
                if "removedSupplier" in roles
                or ("supplier" in roles and notice.row["notice_code"] == "UK10")
            ],
            "awards": [
                _filled(
                    {key: value for key, value in award.items() if key not in notice.row}
                    | {
                        key: award[key]
                        for key in (
                            "status",
                            "value",
                            "value_including_vat",
                            "value_is_with_vat",
                            "currency",
                            "start_date",
                            "end_date",
                            "latest_end_date",
                            "extension",
                            "changes",
                        )
                    }
                )
                for award in notice.awards
            ],
            "documents": [
                _filled(
                    {
                        "type": _text(doc.get("documentType")),
                        "description": _text(doc.get("description")),
                        "url": _text(doc.get("url")),
                        "published_at": _text(doc.get("datePublished")),
                    }
                )
                for doc in _documents(chosen)
            ],
            "history": [
                _filled(
                    {
                        "notice": other.key,
                        "notice_type": other.row["notice_type"],
                        "published_at": other.row["published_at"],
                        "title": other.row["title"],
                        "deadline": other.row["deadline"],
                        "winners": _unique(
                            s.get("name") for award in other.awards for s in award["suppliers"]
                        )[:10],
                        "contracts": [*filter(None, map(_latest, other.contracts))][:10],
                        "url": other.row["url"],
                    }
                )
                for other in history
            ],
        }
        place: Json = {} if unread else {"is_newest_notice": history[0].key == notice.key}
        data |= place
        if options.include_release:
            data["release"] = _finite(chosen)
        notes = []
        if unread:
            notes.append(
                "The other notices of this procurement could not be read, so a newer one may "
                f"exist. Try the same call again. Reason: {unread}."
            )
        elif history[0].key != notice.key:
            place |= {
                "newest_notice": history[0].key,
                "newest_deadline": history[0].row["deadline"],
            }
            notes.append(
                f"{history[0].row['notice_type']} {history[0].key} is newer. Read it before you "
                "act on this one."
            )
        base = _AWARD_NOTE if notice.stage == "award" else _TENDER_NOTE
        data["notes"] = [*notes, _CONTRACT_NOTE if notice.contracts else base]
        return AdapterResult(
            data={key: value for key, value in data.items() if value is not None},
            source_urls=sources,
            primitives=[self._document(_filled(row | place))],
            partial=bool(unread),
        )

    def _document(self, row: Json) -> Primitive:
        return Document(
            id=row["id"],
            provider=self.provider_id,
            title=row["title"],
            summary=row.get("summary"),
            url=row["url"],
            document_type=row["notice_type"],
            published_at=_when(row["published_at"]),
            attributes={key: value for key, value in row.items() if key != "summary"},
        )

    def _award(self, row: Json) -> Primitive:
        names = [str(supplier.get("name")) for supplier in row["suppliers"]]
        winners = ", ".join(names[:3]) + (
            f" and {row['supplier_count'] - 3} more" if len(names) > 3 else ""
        )
        towns = _unique(supplier.get("town") for supplier in row["suppliers"][:1])
        return Award(
            id=f"{row['id']}:{row.get('award_id')}",
            provider=self.provider_id,
            title=row["title"],
            summary=row.get("summary"),
            url=row["url"],
            published_at=_when(row["published_at"]),
            recipient_name=winners,
            recipient_location=towns[0] if towns else None,
            amount=row.get("value"),
            currency=row.get("currency"),
            awarding_agency=row.get("organization"),
            start_date=_when(row.get("start_date")),
            end_date=_when(row.get("end_date")),
            attributes={key: value for key, value in row.items() if key != "summary"},
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [UkTendersAdapter(http)]
