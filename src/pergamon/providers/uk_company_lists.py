"""Two official lists that name UK companies.

The gender pay gap service posts one CSV file a year. Each file holds the size band, pay gap,
address and signatory of employers with 250 or more staff.

HMRC names the firms that import or export each product, month by month, through an OData API. The
API has no sort order and refuses long addresses, so a search first asks for one summed row per
firm, ranks the firms here and then reads the products of the firms on the page.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import unicodedata
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from difflib import get_close_matches
from functools import lru_cache
from importlib import resources
from itertools import accumulate
from typing import Annotated, Any, Literal, cast
from urllib.parse import quote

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
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.utils import as_list, as_object, unread_note

PAY_GAP_HOST = "gender-pay-gap.service.gov.uk"
TRADE_HOST = "api.uktradeinfo.com"
_PAY_GAP = f"https://{PAY_GAP_HOST}"
_TRADE = f"https://{TRADE_HOST}"
_DOWNLOADS = f"{_PAY_GAP}/viewing/download"
_TTL_SECONDS = 21_600.0
_TIMEOUT_SECONDS = 60.0

# The API sends 30,000 rows at a time and refuses a query of more than 2,048 characters.
_PAGE_ROWS = 30_000
_MAX_PAGES = 3
_CODE_ROOM = 900
_SAFE = "$'(),/=+ "
_MAX_CODE_BATCHES = 4
_TRADERS_AT_ONCE = 20
_NAMES_AT_ONCE = 50
_MAX_NAMED = 200
_SHOWN_CODES = 25
_SHOWN_PRODUCTS = 10
# The API answers a search for these words with a refusal, so they are compared here only.
_REFUSED_WORDS = {"SELECT", "UNION"}
_TAX_OFFICE = "AB10 1ZP"

_PAY_GAP_LICENSE = (
    "Open Government Licence v3.0. The service states that all content is available under it, "
    "except where otherwise stated."
)
_TRADE_LICENSE = (
    "Open Government Licence v3.0. UK Trade Info states that most of its content is Crown "
    "copyright and published under it."
)
_PAY_GAP_CREDIT = "Gender pay gap service, GOV.UK. © Crown copyright"
_TRADE_CREDIT = "HM Revenue and Customs, UK Trade Info. © Crown copyright"
_PAY_GAP_NOTE = (
    "Employers type in these figures and choose their own size band. A gap above zero means men "
    "are paid more, and below zero women. Employers with fewer than 250 staff need not report."
)
_TRADE_NOTE = (
    "HMRC names the firm, the product and the month. It gives no value, weight or country by "
    "company. Firms can ask to be left out."
)
_CHAPTER_NOTE = "HMRC files some trade by chapter only, without the product. That is not counted."
_OTHER_NAME = "The firm may trade under another legal name, through an agent, or not at all"
_START_NOTE = (
    "The list starts in January 2016. HMRC added firms that sell to the EU in 2021 and firms that "
    "buy from the EU in 2022, so trade may be older than the first month shown."
)

Size = Literal["under_250", "250_499", "500_999", "1000_4999", "5000_19999", "20000_plus"]
Direction = Literal["import", "export"]
Row = dict[str, Any]
_SIZES: dict[str, Size] = {
    "Less than 250": "under_250",
    "250 to 499": "250_499",
    "500 to 999": "500_999",
    "1,000 to 4,999": "1000_4999",
    "5,000 to 19,999": "5000_19999",
    "20,000 or more": "20000_plus",
}
_NO_SIZE = ("", "Not Provided")
_SIZE_ORDER = {name: order for order, name in enumerate(_SIZES, 1)}
_FIGURES = {
    "median_hourly_pay_gap_percent": "DiffMedianHourlyPercent",
    "mean_hourly_pay_gap_percent": "DiffMeanHourlyPercent",
    "median_bonus_gap_percent": "DiffMedianBonusPercent",
    "mean_bonus_gap_percent": "DiffMeanBonusPercent",
    "men_paid_bonus_percent": "MaleBonusPercent",
    "women_paid_bonus_percent": "FemaleBonusPercent",
}
_QUARTERS = {
    "highest_paid_quarter": "TopQuartile",
    "upper_middle_quarter": "UpperMiddleQuartile",
    "lower_middle_quarter": "LowerMiddleQuartile",
    "lowest_paid_quarter": "LowerQuartile",
}
_EMPLOYER_COLUMNS = {
    *("EmployerName", "EmployerId", "Address", "PostCode", "CompanyNumber", "SicCodes"),
    *("CompanyLinkToGPGInfo", "ResponsiblePerson", "EmployerSize", "CurrentName"),
    *("SubmittedAfterTheDeadline", "DueDate", "DateSubmitted"),
    *_FIGURES.values(),
    *(f"{sex}{quarter}" for quarter in _QUARTERS.values() for sex in ("Male", "Female")),
}
_TRADER_COLUMNS = (
    *("CompanyName", "Address1", "Address2", "Address3", "Address4", "Address5"),
    "PostCode",
)
_MONTHS = {
    name: number
    for number, name in enumerate(
        "January February March April May June July August September October November "
        "December".split(),
        1,
    )
}
_AREAS = {
    "SCOTLAND": "AB DD DG EH FK G HS IV KA KW KY ML PA PH TD ZE".split(),
    "WALES": "CF LD LL NP SA".split(),
    "NORTHERN IRELAND": ["BT"],
    "N IRELAND": ["BT"],
    "NI": ["BT"],
    # Hardly any address says City of London. Its firms write London.
    "CITY OF LONDON": ["EC"],
}
_COUNTRY = r"(ENGLAND|SCOTLAND|WALES|NORTHERN IRELAND|UNITED KINGDOM|U ?K|GREAT BRITAIN|BRITAIN|GB)"
_PLACE_HELP = "Use a town, a county or the start of a postcode such as LS"
# The words of a place name that people write in more than one way.
_SAME_PLACE = {
    r"^KINGSTON UPON HULL$": "HULL",
    r"^GREATER LONDON$": "LONDON",
    r"^CITY OF ": "",
    r"\bSAINT\b": "ST",
    r"^CO ": "COUNTY ",
    r" (ON|UNDER|UPON) ": " UPON ",
}
_REGIONS = {"NORTH", "SOUTH", "EAST", "WEST", "COUNTY"}
# Words that make another place of the word after them.
_OTHER_PLACE = {"NEW", "PORT", "GREATER"}
# A place such as Street in Somerset must be a whole line of the address.
_ROADS = set("AVENUE CLOSE DRIVE GATE HILL HOUSE LANE PARK PLACE ROAD SQUARE STREET WAY".split())

_SIGNER_LABEL = "This is a named person at work. Use the name for business contact only."
_BRAND_LABEL = "This employer looks like a person who trades under a brand name."
_PERSON_LABEL = (
    "This name has no company ending. It may be a person who trades under their own name, and "
    "the address may be a home."
)
_TAX_OFFICE_LABEL = (
    "HMRC published its own office address here. Most firms with it look like firms based abroad."
)
# Words that say a name belongs to a firm and not to a person.
_FIRM_WORDS = re.compile(
    r"\b(LTD|LIMITED|PLC|LLP|LP|INC|LLC|CORP|CORPORATION|COMPANY|CO|CIC|GROUP|HOLDINGS|GMBH|KG|BV"
    r"|NV|SA|SAS|SARL|SRL|SPA|SL|AB|AS|AG|OY|APS|LDA|PTY|UK|GB|EUROPE|INTERNATIONAL|TRUST"
    r"|UNIVERSITY|COLLEGE|SCHOOL|COUNCIL|SERVICES|SOLUTIONS|TRADING|IMPORTS|EXPORTS|PRODUCTS"
    r"|CYFYNGEDIG|CYF)\b"
)
_ENDINGS = set("LTD LIMITED PLC LLP LP CIC CYF CYFYNGEDIG".split())
_DROPPED = _ENDINGS | set("THE AND CO COMPANY UK".split())
# HMRC puts a stray space into long names, as in LIMITE D.
_BROKEN = re.compile(r"\b(L ?I ?M ?I ?T ?E ?D|L ?T ?D|P ?L ?C)\b")
_SHORT_FORMS = {
    "BROS": "BROTHERS",
    "HLDGS": "HOLDINGS",
    "INTL": "INTERNATIONAL",
    "MFG": "MANUFACTURING",
    "SVCS": "SERVICES",
    "TECH": "TECHNOLOGIES",
    "TECHNOLOGY": "TECHNOLOGIES",
}
_LINK_WORDS = set("A AN AND FOR IN OF OR THE".split())
_LETTERS = str.maketrans({"Ø": "O", "Æ": "AE", "Œ": "OE", "Ł": "L", "Đ": "D", "Þ": "TH"})


def _fold(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text.upper().translate(_LETTERS))
    return "".join(c for c in plain if not unicodedata.combining(c))


def _stem(word: str) -> str:
    """One form for singular and plural, in capitals."""
    if word.endswith("IES") and len(word) > 4:
        return word[:-3] + "Y"
    if re.search(r"(SS|X|CH|SH|Z)ES$", word):
        return word[:-2]
    word = word[:-1] if len(word) > 3 and re.search(r"[^SU]S$", word) else word
    # Potatoes and potato.
    return word[:-1] if len(word) > 4 and word.endswith("OE") else word


@lru_cache(maxsize=50_000)
def _words(name: str, dropped: frozenset[str] = frozenset(_DROPPED)) -> tuple[str, ...]:
    """The words that tell one company name from another."""
    text = _fold(name).replace("PUBLIC LIMITED COMPANY", "PLC").replace("&", " AND ")
    # J.D. is one word, while J.BARBOUR is two.
    text = re.sub(r"[.'’‘`]", "", re.sub(r"\.(?=[A-Z0-9]{2})", " ", text))
    text = re.sub(r"\bCO[- ]?OP(ERATIVE)?(S?)\b", r"COOPERATIVE\2", text)
    text = _BROKEN.sub(lambda broken: broken[0].replace(" ", ""), text)
    words = [_SHORT_FORMS.get(word, word) for word in re.findall(r"[A-Z0-9]+", text)]
    return tuple(word for word in words if word not in dropped) or tuple(words)


def _full_name(name: str) -> str:
    """The name without Ltd and the like. HSBC UK Bank and HSBC Bank are two companies."""
    return "".join(_stem(word) for word in _words(name, frozenset(_ENDINGS)))


def _name_rank(typed: str, name: str) -> int | None:
    """How close a published name is to the typed one. 0 is the same name, None is no match."""
    asked, whole = _words(typed), _words(name)
    wanted, own = [_stem(w) for w in asked], [_stem(w) for w in whole]
    if "".join(wanted) == "".join(own):
        return 0 if _full_name(typed) == _full_name(name) else 1
    if own[: len(wanted)] == wanted:
        return 2
    if set(wanted) <= set(own):
        return 3
    # Coca Cola is also Coca-Cola and Cocacola.
    joined = "".join(asked)
    for start in range(len(whole)):
        if any(_stem(run) == _stem(joined) for run in accumulate(whole[start:])):
            return 2 if start == 0 else 3
    return None


def _tokens(text: str) -> set[str]:
    return {_stem(w) for w in re.findall(r"[A-Z0-9]+", _fold(text))} - _LINK_WORDS


@lru_cache(maxsize=1)
def _tables() -> dict[str, Any]:
    path = resources.files("pergamon.data").joinpath("uk_company_lists_words.json")
    return cast("dict[str, Any]", json.loads(path.read_text(encoding="utf-8")))


@lru_cache(maxsize=2)
def _everyday(table: str) -> list[tuple[set[str], list[str], str]]:
    return [
        (_tokens(word), entry["codes"], word)
        for entry in _tables()[table]
        for word in entry["words"]
    ]


def _known_word(table: str, typed: str, *, exact: bool) -> tuple[list[str], str] | None:
    """The codes behind an everyday word, such as laptops or restaurants."""
    tokens = _tokens(typed)
    if exact:
        return next(((codes, word) for own, codes, word in _everyday(table) if own == tokens), None)
    last = _stem((re.findall(r"[A-Z0-9]+", _fold(typed)) or [""])[-1])
    held = [entry for entry in _everyday(table) if entry[0] <= tokens]
    best = max(held, key=lambda entry: (last in entry[0], len(entry[0])), default=None)
    return (best[1], best[2]) if best else None


def _near(typed: str, names: Iterable[str]) -> str:
    """Published names that start like the typed one, as a sentence."""
    size = len(_words(typed))
    shown = {" ".join(_words(name)[:size]): name for name in sorted(names, reverse=True)}
    close = get_close_matches(" ".join(_words(typed)), shown, n=5, cutoff=0.75)
    return f"Names that look close: {', '.join(shown[key] for key in close)}." if close else ""


@dataclass(frozen=True, slots=True)
class _Place:
    """A town, a county, a UK nation or the start of a postcode."""

    postcode: str | None
    areas: tuple[str, ...]
    parts: tuple[tuple[str, ...], ...]

    @classmethod
    def read(cls, typed: str) -> _Place:
        text = " ".join(re.findall(r"[A-Z0-9,]+", re.sub(r"['’]", "", _fold(typed))))
        if areas := _AREAS.get(text):
            return cls(None, tuple(areas), ())
        if re.fullmatch(_COUNTRY, text):
            raise InvalidOptions(f"{typed} is too wide. {_PLACE_HELP}")
        if re.fullmatch(r"[A-Z]{1,2}(\d[A-Z\d]?( ?\d([A-Z]{2})?)?)?", text):
            return cls(text, (), ())
        parts = tuple(part for part in map(cls.split, text.split(",")) if part)
        if not parts:
            raise InvalidOptions(f"No place could be read from {typed}. {_PLACE_HELP}")
        return cls(None, (), parts)

    @staticmethod
    def split(part: str) -> tuple[str, ...]:
        """The words of one address part, without the country."""
        text = re.sub(r"\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b", "", re.sub(r"['’]", "", part))
        text = " ".join(word for word in re.findall(r"[A-Z0-9]+", text) if word != "AND")
        text = re.sub(rf"\b{_COUNTRY}$", "", text).strip()
        for long, short in _SAME_PLACE.items():
            text = re.sub(long, short, text)
        return tuple(text.split())

    def note(self) -> str:
        """How the place was compared."""
        if self.areas:
            return f"The place was read as postcode areas {', '.join(self.areas)}."
        if self.postcode:
            return ""
        return (
            "Place is compared with the published address, so firms that leave out the town or "
            "county are missed. A postcode start such as LS finds all of them."
        )

    def pick(self, firms: dict[Any, tuple[str, str]]) -> set[Any]:
        """The firms in this place, from the address and postcode of each."""
        codes = {key: re.sub(r"[^A-Z0-9]", "", _fold(code)) for key, (_, code) in firms.items()}
        if not self.parts:
            return {key for key, code in codes.items() if self._covers(code)}
        area = {key: (re.match(r"[A-Z]*", code) or [""])[0] for key, code in codes.items()}
        own = {
            key: set(map(self.split, _fold(text).split(","))) for key, (text, _) in firms.items()
        }
        if len(self.parts[0]) == 1 and self.parts[0][0] in _ROADS:
            return {key for key, lines in own.items() if lines.issuperset(self.parts)}
        # West Yorkshire is in Yorkshire, and County Durham is Durham.
        named = {
            key: lines | {line[1:] for line in lines if line and line[0] in _REGIONS}
            for key, lines in own.items()
        }
        whole = {key for key, lines in named.items() if lines.issuperset(self.parts)}
        # An address may hold the town but not the county, and Tunbridge Wells is not Wells. The
        # postcode areas of the addresses that give the whole place settle both.
        asked = self.parts[:1] if whole else self.parts
        areas = {area[key] for key in whole}
        return whole | {
            key
            for key, lines in own.items()
            if (not whole or area[key] in areas)
            and all(any(self._like(place, line) for line in lines) for place in asked)
        }

    def _covers(self, code: str) -> bool:
        outward = code[:-3]
        area = (re.match(r"[A-Z]*", code) or [""])[0]
        if not self.postcode:
            return area in self.areas
        wanted = self.postcode.replace(" ", "")
        if " " in self.postcode or len(wanted) > 4:
            return code.startswith(wanted)
        # SW1 also covers SW1A, but not SW10.
        return wanted in (area, outward, re.sub(r"[A-Z]$", "", outward))

    @staticmethod
    def _like(place: tuple[str, ...], line: tuple[str, ...]) -> bool:
        """Newcastle is also Newcastle upon Tyne, and Hackney London is in London."""
        size = len(place)
        short, long = sorted((place, line), key=len)
        if short and long[: len(short)] == short and long[len(short) :][:1] in ((), ("UPON",)):
            return True
        # Leeds Road is not in Leeds, and New York is not York.
        return line[-size:] == place and not _OTHER_PLACE.intersection(line[-size - 1 : -size])

    def filter(self) -> str:
        """The same question for the API. It lets a few more firms through than ``pick``."""
        if self.areas == tuple(_AREAS["WALES"]):
            raise InvalidOptions(
                "HMRC refuses a search for all of Wales. Use one postcode area, such as CF for "
                "Cardiff, or a town"
            )
        starts = self.areas or ((self.postcode,) if self.postcode else ())
        if starts:
            code = starts[0]
            if self.postcode and re.fullmatch(r"[A-Z]{1,2}\d[A-Z\d]?\d[A-Z]{2}", code):
                starts = (f"{code[:-3]} {code[-3:]}",)
            elif self.postcode and " " not in code and len(code) > 4:
                starts = (code[:3],)
            return " or ".join(f"startswith(Trader/PostCode,'{start}')" for start in starts)
        words = [word for word in self.parts[0] if word not in _REFUSED_WORDS | {"COUNTY"}]
        if not words:
            raise InvalidOptions(f"HMRC cannot search for this place. {_PLACE_HELP}")
        word = max(words, key=len).removesuffix("S")  # Kings Lynn is also King's Lynn.
        road = word in _ROADS and len(self.parts[0]) == 1
        test = "Trader/Address{} eq '{}'" if road else "contains(Trader/Address{},'{}')"
        return " or ".join(test.format(n, word) for n in range(1, 6))


def _some_letters(value: str | None) -> str | None:
    if value is not None and not re.search(r"[A-Z0-9]", _fold(value)):
        raise ValueError("Use at least one letter or number")
    return value


_NAME = Field(
    default=None,
    min_length=2,
    max_length=120,
    description=(
        "Words in the company name. Accents, capitals, punctuation and Ltd do not matter."
    ),
)
_PLACE = Field(
    default=None,
    min_length=1,
    max_length=60,
    description=(
        "Town or county in the published address, such as Leeds or Kent, a postcode start such "
        "as LS1 or HG, or Scotland, Wales or Northern Ireland."
    ),
)
_TRADER_PLACE = Field(
    default=None,
    min_length=1,
    max_length=60,
    description=(
        "Town or county in the published address, such as Leeds or Kent, a postcode start such "
        "as LS1 or HG, or Scotland or Northern Ireland. HMRC refuses a search for all of Wales, "
        "so use one postcode area there, such as CF."
    ),
)
_LIMIT = Field(default=20, ge=1, le=100, description="How many rows to return.")
_OFFSET = Field(default=0, ge=0, le=100_000, description="Rows to skip, for paging.")
_PRODUCT = Field(
    default=None,
    min_length=2,
    max_length=80,
    description=(
        "One product in plain words, such as coffee, bicycles or steel tubes. The answer shows "
        "which commodity codes were used."
    ),
)
_CODE = Field(
    default=None,
    description=(
        "Commodity codes of 2, 4, 6 or 8 digits, such as 0901 for coffee. A list finds any of "
        "them. Use this in place of product for an exact match."
    ),
)
_DIRECTION = Field(
    default=None, description="import or export. Leave out for firms that do either."
)


class EmployerSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str | None = _NAME
    industry: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description=(
            "Industry in plain words, such as restaurants, software or care homes, or a UK SIC "
            "code of 2 to 5 digits such as 5610."
        ),
    )
    place: str | None = _PLACE
    size: Size | list[Size] | None = Field(
        default=None, description="Staff size band. A list finds any of them."
    )
    min_median_gap: float | None = Field(
        default=None,
        ge=-1_000,
        le=100,
        description="Smallest median hourly pay gap in percent. 20 finds gaps of 20% and more.",
    )
    submitted_late: bool | None = Field(
        default=None, description="Only employers that reported late, or only those on time."
    )
    year: int | None = Field(
        default=None,
        ge=2017,
        le=2100,
        description=(
            "First year of a reporting year. 2025 means 2025 to 2026. Leave out for the newest "
            "year whose deadline has passed."
        ),
    )
    sort: Literal["best_match", "size", "gap", "name"] = Field(
        default="best_match",
        description="best_match puts the closest name first and then the largest employers.",
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    _letters = field_validator("name", "industry", "place")(_some_letters)


class EmployerGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    company_number: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9]{1,8}$",
        description="Companies House number, with or without leading zeros.",
    )
    employer_id: int | None = Field(
        default=None, ge=1, le=99_999_999, description="The employer_id from employers.search."
    )
    name: str | None = _NAME
    from_year: int | None = Field(
        default=None, ge=2017, le=2100, description="First reporting year to return."
    )

    _letters = field_validator("name")(_some_letters)

    @model_validator(mode="after")
    def _one(self) -> EmployerGet:
        if sum(v is not None for v in (self.company_number, self.employer_id, self.name)) != 1:
            raise ValueError("Give one of company_number, employer_id and name")
        return self


class _Products(BaseModel, extra="forbid", str_strip_whitespace=True):
    product: str | None = _PRODUCT
    commodity_code: str | Annotated[list[str], Field(max_length=10)] | None = _CODE
    direction: Direction | None = _DIRECTION

    _product = field_validator("product")(_some_letters)

    @field_validator("commodity_code")
    @classmethod
    def _digits(cls, value: str | list[str] | None) -> list[str] | None:
        if value is None:
            return None
        codes = [
            re.sub(r"[ .]", "", code) for code in ([value] if isinstance(value, str) else value)
        ]
        if not codes or not all(re.fullmatch(r"\d\d(\d\d){0,4}", code) for code in codes):
            raise ValueError("Use commodity codes of 2, 4, 6 or 8 digits")
        # Customs codes of 10 digits start with the 8 digits that this list uses.
        return [code[:8] for code in codes]

    @model_validator(mode="after")
    def _either(self) -> _Products:
        if self.product and self.commodity_code:
            raise ValueError("Give product or commodity_code, not both")
        return self


class TraderSearch(_Products):
    name: str | None = _NAME
    place: str | None = _TRADER_PLACE
    months: int | None = Field(
        default=None,
        ge=1,
        le=240,
        description=(
            "Only firms that traded in the newest published months, this many. Leave out for 12 "
            "months, for 3 months when you give only a place, or for every month since 2016 when "
            "you give a name that fewer than 200 firms have. A common product over many years "
            "can take half a minute."
        ),
    )
    include_tax_office_addresses: bool = Field(
        default=False,
        description=(
            "Also return firms that HMRC lists under its own office address. Most look like firms "
            "based abroad. A search by name always returns them."
        ),
    )
    limit: int = Field(default=20, ge=1, le=40, description="How many firms to return.")
    offset: int = _OFFSET

    _letters = field_validator("name", "place")(_some_letters)

    @model_validator(mode="after")
    def _something(self) -> TraderSearch:
        if not (self.product or self.commodity_code or self.name or self.place):
            raise ValueError("Give a product, a commodity_code, a name or a place")
        return self


class TraderGet(_Products):
    trader_id: int | None = Field(
        default=None, ge=1, le=999_999_999, description="The trader_id from traders.search."
    )
    name: str | None = _NAME
    include_months: bool = Field(
        default=False, description="List every month of trade for each product."
    )
    limit: int = Field(default=50, ge=1, le=500, description="How many products to return.")
    offset: int = _OFFSET

    _letters = field_validator("name")(_some_letters)

    @model_validator(mode="after")
    def _one(self) -> TraderGet:
        if (self.trader_id is None) == (self.name is None):
            raise ValueError("Give trader_id or name")
        return self


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def _stamp(text: str) -> str | None:
    return text.replace("/", "-").replace(" 00:00:00", "").replace(" ", "T") or None


def _reporting_year(year: int) -> str:
    return f"{year} to {year + 1}"


def _company_number(text: str) -> str:
    """00445790 and 445790 are the same company, and so are SC016876 and SC16876."""
    return re.sub(r"^([A-Z]*)0+", r"\1", text.upper().strip())


def _sic_codes(text: str) -> list[str]:
    # The files drop a leading zero. Code 1 is the service's own mark for the public sector.
    return [code if code == "1" else code.zfill(5) for code in re.findall(r"\d+", text)]


def _industry_codes(typed: str) -> tuple[list[str], str]:
    """First digits of the SIC codes that an industry means, and how they were chosen."""
    if re.fullmatch(r"[\d. ]+", typed):
        code = re.sub(r"\D", "", typed)
        if code != "1" and not 2 <= len(code) <= 5:
            raise InvalidOptions("industry needs a UK SIC code of 2 to 5 digits, or words")
        return [code], f"industry was read as SIC code {code}."
    if not _tokens(typed):
        raise InvalidOptions(f"No industry is known for {typed}. Use a word such as software")
    found = _known_word("industries", typed, exact=True)
    if found is None:
        divisions = _tables()["divisions"]
        codes = [code for code, name in divisions.items() if _tokens(typed) <= _tokens(name)]
        found = (codes, typed) if codes else _known_word("industries", typed, exact=False)
    if found is None:
        words = sorted(word for _, _, word in _everyday("industries"))
        near = get_close_matches(typed.lower(), words, n=5, cutoff=0.6)
        hint = f" Try {', '.join(near)}." if near else ""
        raise InvalidOptions(f"No industry is known for {typed}.{hint} A UK SIC code works too")
    codes, word = found
    if codes == ["1"]:
        return codes, f"industry was read as {word}, which the service marks with code 1."
    return codes, f"industry was read as {word}, SIC codes that start with {', '.join(codes)}."


def _industry_name(code: str) -> str:
    if code == "1":
        return "Public sector"
    return str(_tables()["divisions"].get(code[:2], "Unknown"))


def _signer(text: str) -> JsonValue:
    name, _, title = " ".join(text.split()).partition("(")
    if not name:
        return None
    return {
        "name": name.strip(),
        "job_title": title.removesuffix(")") or None,
        "note": _SIGNER_LABEL,
    }


def _report(row: Row, year: int) -> dict[str, JsonValue]:
    """What one employer reported for one year."""
    return {
        "reporting_year": _reporting_year(year),
        "size": row["EmployerSize"] if row["EmployerSize"] in _SIZES else None,
        **{key: _number(row[column]) for key, column in _FIGURES.items()},
        **{
            f"{key}_percent": {
                "men": _number(row[f"Male{column}"]),
                "women": _number(row[f"Female{column}"]),
            }
            for key, column in _QUARTERS.items()
        },
        "responsible_person": _signer(row["ResponsiblePerson"]),
        "statement_url": row["CompanyLinkToGPGInfo"].strip() or None,
        "submitted": _stamp(row["DateSubmitted"]),
        "deadline": _stamp(row["DueDate"]),
        "submitted_late": row["SubmittedAfterTheDeadline"] == "True",
    }


def _employer(row: Row) -> dict[str, JsonValue]:
    """Who the employer is."""
    codes = _sic_codes(row["SicCodes"])
    renamed = row["EmployerName"] != row["CurrentName"]
    name = _fold(row["CurrentName"])
    person = re.search(r"\bT/AS?\b", name) and not _FIRM_WORDS.search(name)
    return {
        "name": row["CurrentName"] or row["EmployerName"],
        "name_when_reported": row["EmployerName"] if renamed else None,
        "note": _BRAND_LABEL if person else None,
        "employer_id": int(row["EmployerId"]),
        "company_number": row["CompanyNumber"] or None,
        "address": " ".join(row["Address"].split()) or None,
        "postcode": " ".join(row["PostCode"].replace("\u200b", "").split()) or None,
        "sic_codes": cast("list[JsonValue]", codes),
        "industries": cast("list[JsonValue]", list(dict.fromkeys(map(_industry_name, codes)))),
        "url": f"{_PAY_GAP}/employers/{row['EmployerId']}",
    }


def _ranker(typed: str) -> Callable[[Row], int | None]:
    """How close an employer is to a typed name, by its present or its former name."""
    # The same name comes back every year.
    rank = lru_cache(maxsize=None)(lambda name: _name_rank(typed, name))

    def test(row: Row) -> int | None:
        found = [rank(row["CurrentName"]), rank(row["EmployerName"])]
        return min((one for one in found if one is not None), default=None)

    return test


def _change(new: dict[str, JsonValue], old: dict[str, JsonValue], key: str) -> JsonValue:
    before, after = old[key], new[key]
    if not isinstance(before, float) or not isinstance(after, float):
        return None
    return {
        "from_year": old["reporting_year"],
        "from": before,
        "to_year": new["reporting_year"],
        "to": after,
        "change_in_points": round(after - before, 2),
    }


class _Commodities:
    """The names of all commodity codes, and the codes that a product means."""

    def __init__(self, rows: Iterable[Row]) -> None:
        self.names = {
            row["CommoditySearchId"]: " ".join((row["Description"] or "").split()) for row in rows
        }
        self.items = sorted(code for code in self.names if len(code) == 8)
        if not self.items:
            raise UpstreamError("HMRC sent no commodity names")
        self._first = {code: self._leading(name) for code, name in self.names.items()}

    @staticmethod
    def _leading(name: str) -> list[set[str]]:
        """What the item is, without what it is for, made with or kept apart from."""
        plain = re.sub(r"\([^()]*(\)|$)", " ", name)
        cut = (
            r"\b(for|used|of a kind|designed|incorporating|with|without|obtained|from|whether|not"
            r"|nor|containing|other than|except|excluding|excl)\b"
        )
        found = (re.split(cut, part)[0] for part in plain.split(";"))
        return [
            _tokens(p) for p in found if not re.match(r"\s*(other )?(parts|accessories)\b", p, re.I)
        ]

    def shorten(self, codes: Iterable[str]) -> list[str]:
        """Leave out codes that a shorter code in the list already covers."""
        held = set(codes)
        return sorted(c for c in held if not any(c[:n] in held for n in (2, 4, 6) if n < len(c)))

    def _narrow(self, code: str, wanted: set[str]) -> list[str]:
        """Apples without the pears that share the heading Apples, pears and quinces."""
        under = [item for item in self.items if item.startswith(code)]
        named = {item for item in under if any(wanted <= part for part in self._first[item])}
        if len(named) in (0, len(under)):
            return [code]
        heading = self.names[code]
        listed = [_tokens(one) for one in re.split(r",|;|\band\b|e\.g\.", heading)]
        if wanted <= listed[0] and not re.search(r"\bother\b", heading):
            # The heading is about the product, so only codes that name another item go. A word
            # such as fresh describes the product too and marks no other item.
            words = {item: set().union(*self._first[item]) for item in under}
            shared = set().union(*(words[item] for item in named))
            others = [one for one in listed if one and not one & wanted and not one <= shared]
            named |= {item for item in under if not any(one <= words[item] for one in others)}
            if len(named) == len(under):
                return [code]
        gone = {item[:6] for item in under if item not in named}
        return [item if item[:6] in gone else item[:6] for item in named]

    def find(self, product: str) -> tuple[list[str], str]:
        wanted = _tokens(product)
        if not wanted:
            raise InvalidOptions(f"No product could be read from {product}. Name one, such as tea")
        if known := _known_word("products", product, exact=True):
            return known[0], f"{product} is a well-known word for these codes."
        # A chapter such as "Coffee, tea, mate and spices" is too wide for one product.
        first = [
            code
            for code, parts in self._first.items()
            if len(code) > 2 and any(wanted <= part for part in parts)
        ]
        if first:
            narrow = [one for code in self.shorten(first) for one in self._narrow(code, wanted)]
            return self.shorten(narrow), (
                f"The names of these codes start with or list {product}. Check codes_used, and "
                "give a commodity_code for a closer match."
            )
        if held := self.mentions(product):
            return held, f"These codes mention {product} in their description."
        if known := _known_word("products", product, exact=False):
            return known[0], f"No code names {product}, so {known[1]} was used."
        vocabulary = {word for _, _, word in _everyday("products")}
        near = get_close_matches(product.lower(), sorted(vocabulary), n=5, cutoff=0.6)
        raise InvalidOptions(
            f"No commodity name fits {product}. "
            + (f"Try {', '.join(near)}. " if near else "")
            + "Customs names are formal, such as footwear for shoes. A commodity_code works too"
        )

    def mentions(self, product: str) -> list[str]:
        wanted = _tokens(product)
        plain = {c: re.sub(r"\(excl\.[^()]*(\)|$)", " ", n) for c, n in self.names.items()}
        return self.shorten(c for c, n in plain.items() if len(c) > 2 and wanted <= _tokens(n))

    def clauses(self, codes: Iterable[str]) -> list[str]:
        """The codes as number ranges that hold no other code. Chapters keep a code of their own."""
        starts = tuple(codes)
        out = [f"CommodityId eq {int(code)}" for code in starts if len(code) == 2]
        first = last = None
        for code in [*self.items, ""]:
            if code and code.startswith(starts):
                first, last = first or code, code
            elif first and last:
                one = f"CommodityId eq {int(first)}"
                wide = f"CommodityId ge {int(first)} and CommodityId le {int(last)}"
                out.append(one if first == last else wide)
                first = last = None
        return out

    def item(self, number: int) -> dict[str, JsonValue]:
        if number < 100:
            chapter = f"{number:02}"
            name = self.names.get(chapter, "unknown")
            told = f"Chapter {chapter}, {name}. HMRC does not say which product."
            return {"code": chapter, "name": told}
        code = f"{number:08}"
        return {"code": code, "name": self.names.get(code) or None}


def _batches(clauses: Sequence[str]) -> list[str]:
    """Join filter clauses into as few queries as the length limit allows."""
    out: list[str] = []
    for clause in clauses:
        if out and len(out[-1]) + len(clause) < _CODE_ROOM:
            out[-1] += f" or {clause}"
        else:
            out.append(clause)
    return out


def _month(number: int) -> str:
    return f"{number // 100}-{number % 100:02}"


def _months_before(month: int, count: int) -> int:
    index = month // 100 * 12 + month % 100 - 1 - count
    return index // 12 * 100 + index % 12 + 1


def _named_months(text: str | None) -> list[int]:
    """Read a list such as "October 2026,June 2026"."""
    pairs = [part.split() for part in (text or "").split(",") if part.strip()]
    return sorted(int(year) * 100 + _MONTHS[name] for name, year in pairs)


def _trader(row: Row, trader_id: int) -> dict[str, JsonValue]:
    """Who the trader is. The address may be a home, so the row says when that is likely."""
    cells = {key: " ".join((row.get(key) or "").split()) for key in _TRADER_COLUMNS}
    address = ", ".join(cells[key] for key in _TRADER_COLUMNS[1:6] if cells[key])
    note = None
    if _tax_office(row):
        note = _TAX_OFFICE_LABEL
    elif not _is_firm(cells["CompanyName"]):
        note = _PERSON_LABEL
    return {
        "trader_id": trader_id,
        "name": cells["CompanyName"] or None,
        "address": address or None,
        "postcode": cells["PostCode"] or None,
        "note": note,
        "url": f"{_TRADE}/Trader?$filter=TraderId%20eq%20{trader_id}",
    }


def _is_firm(name: str) -> bool:
    text = _fold(name).replace(".", "")
    # Long names hold stray spaces, as in LIMITE D. Gongsi is Chinese for company.
    joined = re.sub(r"[^A-Z]", "", text)
    return bool(_FIRM_WORDS.search(text) or re.search(r"(LIMITED|LTD|PLC|LLP|GONGSI)$", joined))


def _any_trader(ids: Iterable[int]) -> str:
    return " or ".join(f"TraderId eq {trader_id}" for trader_id in ids)


def _groups(ids: Iterable[int], size: int) -> list[list[int]]:
    held = list(ids)
    return [held[start : start + size] for start in range(0, len(held), size)]


def _tax_office(row: Row) -> bool:
    lines = " ".join((row.get(key) or "") for key in _TRADER_COLUMNS[1:6])
    return row.get("PostCode") == _TAX_OFFICE or bool(
        re.search(r"\bH ?M ?REVENUE\b|\bHMRC\b", _fold(lines))
    )


def _held(word: str) -> str:
    """A filter for names that may hold this word in another spelling."""
    if word.startswith("COOPERATIVE"):
        forms = ["CO-OP", "CO OP", "COOP"]
    else:
        form = _stem(word)
        if len(form) > 3 and form.endswith("Y"):
            form = form[:-1]  # Supply is also supplies.
        if len(form) > 4 and form[0] in "DLO":
            form = form[1:]  # ONeill is also O'Neill.
        forms = [form]
    return " or ".join(f"contains(CompanyName,'{form}')" for form in forms)


def _name_filter(typed: str) -> str:
    """Ask the API for names that hold the longer typed words. Names are compared in full here."""
    words = [w for w in _words(typed) if w not in _REFUSED_WORDS and w not in _SHORT_FORMS.values()]
    long = [_held(w) for w in words if len(w) > 2]
    if long:
        return " and ".join(f"({test})" for test in long)
    if len(words) == 1:
        return f"startswith(CompanyName,'{words[0]}')"
    if words:
        forms = [gap.join(words) for gap in ("", " ", ".", "&", " & ", " AND ")]
        return " or ".join(f"contains(CompanyName,'{form}')" for form in forms)
    raise InvalidOptions("HMRC cannot search for this name. Add another word of the name")


def _traded(rows: list[Row], names: _Commodities) -> dict[str, JsonValue]:
    """The products of one firm from summed rows, newest trade first."""
    products: dict[int, dict[int, Row]] = defaultdict(dict)
    for row in rows:
        products[row["CommodityId"]][row["TradeTypeId"]] = row

    def span(row: Row | None) -> JsonValue:
        if row is None:
            return None
        return {
            "first_month": _month(row["first"]),
            "last_month": _month(row["last"]),
            "months": row["n"],
        }

    order = sorted(
        products,
        key=lambda p: (
            -max(row["last"] for row in products[p].values()),
            -sum(row["n"] for row in products[p].values()),
            p,
        ),
    )
    out: dict[str, JsonValue] = {}
    for kind, label in ((1, "imports"), (2, "exports")):
        held = [row for row in rows if row["TradeTypeId"] == kind]
        out[label] = (
            {
                "first_month": _month(min(row["first"] for row in held)),
                "last_month": _month(max(row["last"] for row in held)),
                "products": len(held),
            }
            if held
            else None
        )
    out["products"] = [
        names.item(product)
        | {
            "imported": span(products[product].get(1)),
            "exported": span(products[product].get(2)),
        }
        for product in order[:_SHOWN_PRODUCTS]
    ]
    out["products_total"] = len(products)
    return out


class UkCompanyListsAdapter(SourceAdapter):
    provider_id = "uk-company-lists"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._memory = Memory(_TTL_SECONDS)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="UK large employers and UK importers and exporters",
            description=(
                "Two official UK lists. The gender pay gap service covers employers with 250 or "
                "more staff, with company number, size band, industry, address, signatory and "
                "yearly pay gap since 2017. HMRC names the firms that import or export each "
                "product by month since 2016, with address. No key is needed."
            ),
            homepage=_DOWNLOADS,
            license=(
                "Open Government Licence v3.0 for both lists. The pay gap service applies it to "
                "all content and UK Trade Info to most of its content, unless stated otherwise."
            ),
            attribution=f"{_PAY_GAP_CREDIT}. {_TRADE_CREDIT}",
            capabilities=(
                CapabilityDescriptor(
                    id="employers.search",
                    summary=(
                        "Which UK companies with 250 or more employees fit an industry, a town or "
                        "a size band, and how many staff do they have?"
                    ),
                    input_model=EmployerSearch,
                ),
                CapabilityDescriptor(
                    id="employers.get",
                    summary=(
                        "How many employees does this UK company have, who signed its gender pay "
                        "gap report and how did it change by year?"
                    ),
                    input_model=EmployerGet,
                ),
                CapabilityDescriptor(
                    id="traders.search",
                    summary=(
                        "Which UK companies are importers or exporters of a given product, and "
                        "where are they?"
                    ),
                    input_model=TraderSearch,
                ),
                CapabilityDescriptor(
                    id="traders.get",
                    summary=(
                        "Which products does this UK importer or exporter trade, and since "
                        "when?"
                    ),
                    input_model=TraderGet,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {capability.id for capability in self.descriptor.capabilities}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, EmployerSearch):
            return await self._employer_search(options)
        if isinstance(options, EmployerGet):
            return await self._employer_get(options)
        if isinstance(options, TraderSearch):
            return await self._trader_search(options)
        return await self._trader_get(cast(TraderGet, options))

    # Employers

    async def _get(self, url: str, host: str) -> HttpResult:
        return await self._http.get(url, allowed_hosts=(host,), timeout_seconds=_TIMEOUT_SECONDS)

    async def _years(self) -> tuple[list[int], int]:
        """Every year with a file, and the newest one whose deadline has passed."""

        async def build() -> tuple[list[int], int]:
            result = await self._get(_DOWNLOADS, PAY_GAP_HOST)
            ensure_success(result, provider="The gender pay gap service")
            years = sorted(
                {int(y) for y in re.findall(r"/viewing/download-data/(\d{4})", result.text)}
            )
            text = " ".join(re.sub(r"<[^>]+>", " ", result.text).split())
            closed = re.search(r"deadlines have passed is (\d{4}) to", text)
            if not years or not closed or int(closed[1]) not in years:
                raise UpstreamError(f"{_DOWNLOADS} no longer lists its yearly files")
            return years, int(closed[1])

        return await self._memory.remember("years", build)

    async def _file(self, year: int) -> bytes:
        async def build() -> bytes:
            result = await self._get(f"{_DOWNLOADS}-data/{year}", PAY_GAP_HOST)
            ensure_success(result, provider="The gender pay gap service")
            head = next(
                csv.reader([result.content[:4_000].decode("utf-8-sig", "ignore").split("\n")[0]])
            )
            if missing := sorted(_EMPLOYER_COLUMNS - {name.strip() for name in head}):
                raise UpstreamError(f"The pay gap file for {year} has no columns {missing}")
            # Only the year that is still open can have no reports yet.
            _, closed = await self._years()
            if year <= closed and not result.content.partition(b"\n")[2].strip():
                raise UpstreamError(
                    f"The pay gap file for {year} has no rows, so this is not evidence that an "
                    "employer did not report"
                )
            return await asyncio.to_thread(zlib.compress, result.content, 1)

        return await self._memory.remember(f"file {year}", build)

    async def _scan(self, years: list[int], fits: Callable[[Row], bool]) -> dict[int, list[Row]]:
        """The rows that fit, by year. One file at a time is unpacked, so memory stays small."""
        packed = await asyncio.gather(*map(self._file, years))

        def work() -> dict[int, list[Row]]:
            held = {}
            for year, content in zip(years, packed, strict=True):
                text = zlib.decompress(content).decode("utf-8-sig", "replace")
                held[year] = [
                    row for row in csv.DictReader(io.StringIO(text, newline="")) if fits(row)
                ]
            return held

        return await asyncio.to_thread(work)

    async def _employer_search(self, options: EmployerSearch) -> AdapterResult:
        years, closed = await self._years()
        year = options.year or closed
        if year not in years:
            raise InvalidOptions(
                f"The service has files from {years[0]} to {years[-1]}. {year} is not one of them"
            )
        rows = (await self._scan([year], lambda row: True))[year]
        notes = [f"This is the reporting year {_reporting_year(year)}."]
        if year > closed:
            notes.append("Its deadline has not passed, so most employers have not reported yet.")
        tests: dict[str, Callable[[Row], bool]] = {}
        ranks: dict[str, int] = {}
        if options.name:
            rank = _ranker(options.name)
            ranks = {row["EmployerId"]: n for row in rows if (n := rank(row)) is not None}
            tests["name"] = lambda row: row["EmployerId"] in ranks
        if options.industry:
            codes, read = _industry_codes(options.industry)
            # Code 1 is the public sector, while 10 to 19 are manufacturers.
            starts = tuple(code for code in codes if code != "1")
            notes.append(read)
            notes.append(
                f"{sum(not row['SicCodes'].strip() for row in rows):,} employers list no industry."
            )
            tests["industry"] = lambda row: any(
                own in codes if own == "1" else own.startswith(starts)
                for own in _sic_codes(row["SicCodes"])
            )
        if options.place:
            place = _Place.read(options.place)
            there = place.pick({r["EmployerId"]: (r["Address"], r["PostCode"]) for r in rows})
            tests["place"] = lambda row: row["EmployerId"] in there
            notes.append(place.note())
        if options.size:
            sizes = [options.size] if isinstance(options.size, str) else options.size
            tests["size"] = lambda row: _SIZES.get(row["EmployerSize"]) in sizes
            unread = {row["EmployerSize"] for row in rows} - {*_SIZES, *_NO_SIZE}
            if unread and not any(map(tests["size"], rows)):
                raise UpstreamError(
                    f"The pay gap file for {year} has employer sizes that could not be read, such "
                    f"as {min(unread)!r}, so this is not evidence that no employer has this size"
                )
        if (least := options.min_median_gap) is not None:
            tests["min_median_gap"] = lambda row: (
                (gap := _number(row["DiffMedianHourlyPercent"])) is not None and gap >= least
            )
        if (late := options.submitted_late) is not None:
            if rows and not {row["SubmittedAfterTheDeadline"] for row in rows} & {"True", "False"}:
                raise UpstreamError(f"The pay gap file for {year} no longer says who was late")
            tests["submitted_late"] = lambda row: (
                (row["SubmittedAfterTheDeadline"] == "True") is late
            )
        found = [row for row in rows if all(test(row) for test in tests.values())]

        def order(row: Row) -> tuple[Any, ...]:
            name = row["CurrentName"].upper()
            size = -_SIZE_ORDER.get(row["EmployerSize"], 0)
            gap = -(_number(row["DiffMedianHourlyPercent"]) or 0.0)
            return {
                "best_match": (ranks.get(row["EmployerId"], 0), size, name),
                "size": (size, name),
                "gap": (gap, name),
                "name": (name,),
            }[options.sort]

        found.sort(key=order)
        page = found[options.offset : options.offset + options.limit]
        if not found:
            notes += await self._why_no_employer(options, tests, rows, year, years)
        elif not page:
            notes.append(f"offset is past the last of {len(found):,} employers.")
        shown = [_employer(row) | _report(row, year) for row in page]
        data: dict[str, JsonValue] = {
            "employers": cast("list[JsonValue]", shown),
            "count": len(shown),
            "total": len(found),
            "reporting_year": _reporting_year(year),
            "note": " ".join(filter(None, [*notes, _PAY_GAP_NOTE])),
        }
        return self._result(
            data,
            [self._employer_item(facts) for facts in shown],
            [_DOWNLOADS, f"{_DOWNLOADS}-data/{year}"],
            total=len(found),
            offset=options.offset,
        )

    async def _why_no_employer(
        self,
        options: EmployerSearch,
        tests: dict[str, Callable[[Row], bool]],
        rows: list[Row],
        year: int,
        years: list[int],
    ) -> list[str]:
        alone = {label: sum(map(test, rows)) for label, test in tests.items()}
        counts = ", ".join(f"{label} fits {count:,}" for label, count in alone.items())
        notes = [f"No employer fits. Each filter alone, {counts}."]
        if options.name and not alone["name"]:
            rank = _ranker(options.name)
            held = await self._scan([y for y in years if y != year], lambda r: rank(r) is not None)
            seen = {row["CurrentName"]: y for y, found in held.items() for row in found}
            if seen:
                shown = [f"{name} in {_reporting_year(y)}" for name, y in list(seen.items())[:5]]
                notes.append(f"Other years have a report from {', '.join(shown)}.")
            else:
                notes.append(
                    "No other year has this name either. The employer may report under another "
                    "legal name, or have fewer than 250 staff."
                )
                notes.append(_near(options.name, {row["CurrentName"] for row in rows}))
        return [note for note in notes if note]

    async def _employer_get(self, options: EmployerGet) -> AdapterResult:
        years, closed = await self._years()
        notes: list[str] = []
        if options.name:
            rank = _ranker(options.name)
            found = await self._scan(years, lambda row: rank(row) is not None)
            names = {row["EmployerId"]: row["CurrentName"] for y in years for row in found[y]}
            ranks: dict[str, int] = {}
            for row in (row for y in years for row in found[y]):
                key = row["EmployerId"]
                ranks[key] = min(cast(int, rank(row)), ranks.get(key, 9))
            if not ranks:
                rows = (await self._scan([closed], lambda row: True))[closed]
                near = _near(options.name, {row["CurrentName"] for row in rows})
                raise ResourceNotFound(
                    f"No employer named {options.name} has reported a pay gap. Employers with "
                    f"fewer than 250 staff need not report. {near}".strip()
                )
            same = [key for key, one in ranks.items() if one == min(ranks.values())]
            others = [f"{names[key]} (employer_id {key})" for key in ranks if key != same[0]][:8]
            if len(same) > 1:
                raise InvalidOptions(
                    f"{len(ranks)} employers fit {options.name}. Use an employer_id. They are "
                    f"{names[same[0]]} (employer_id {same[0]}), {', '.join(others)}"
                )
            if others:
                notes.append(f"Other employers with this name are {', '.join(others)}.")
            wanted: Callable[[Row], bool] = lambda row: row["EmployerId"] == same[0]  # noqa: E731
        elif options.employer_id:
            wanted = lambda row: row["EmployerId"] == str(options.employer_id)  # noqa: E731
        else:
            number = _company_number(options.company_number or "")
            if not re.search(r"\d", number):
                raise ResourceNotFound(
                    f"{options.company_number} is not a company number. Public bodies and "
                    "partnerships have none, so use their employer_id or name"
                )
            wanted = lambda row: _company_number(row["CompanyNumber"]) == number  # noqa: E731
        held = await self._scan(years, wanted)
        own = {year: rows[0] for year, rows in held.items() if rows}
        if not own:
            asked = options.company_number or options.employer_id
            raise ResourceNotFound(
                f"No employer with the number {asked} has reported a pay gap. Employers with fewer "
                "than 250 staff need not report. Public bodies have no company number"
            )
        newest = max(own)
        since = options.from_year or years[0]
        reports = [_report(own[year], year) for year in sorted(own, reverse=True) if year >= since]
        if not reports:
            notes.append(f"The last report is for {_reporting_year(newest)}, before from_year.")
        gone = [y for y in years if since <= y <= closed and y not in own]
        if gone:
            notes.append(
                f"There is no report for {', '.join(map(_reporting_year, gone))}. The employer may "
                "have had fewer than 250 staff or not reported."
            )
            if 2019 in gone:
                notes.append("Deadlines were not enforced for 2019 to 2020.")
        if closed not in own and newest < closed:
            notes.append(f"The size and address are from {_reporting_year(newest)}.")
        facts = _employer(own[newest]) | {
            "size": _report(own[newest], newest)["size"],
            "size_reported_for": _reporting_year(newest),
        }
        changes: dict[str, JsonValue] = {}
        if len(own) > 1:
            # from_year shortens the list of reports only.
            new = _report(own[newest], newest)
            for label, year in (
                ("since_previous_report", sorted(own)[-2]),
                ("since_first_report", min(own)),
            ):
                old = _report(own[year], year)
                changes[label] = {
                    "size_from": old["size"],
                    "size_to": new["size"],
                    "median_hourly_pay_gap": _change(new, old, "median_hourly_pay_gap_percent"),
                    "mean_hourly_pay_gap": _change(new, old, "mean_hourly_pay_gap_percent"),
                }
        data: dict[str, JsonValue] = {
            "employer": facts,
            "changes": changes or None,
            "reports": cast("list[JsonValue]", reports),
            "count": len(reports),
            "note": " ".join([*notes, _PAY_GAP_NOTE]),
        }
        item = self._employer_item(facts | (reports[0] if reports else {}))
        links = [_DOWNLOADS, *(f"{_DOWNLOADS}-data/{y}" for y in sorted(own, reverse=True))]
        return self._result(data, [item], links)

    # Traders

    async def _query(self, table: str, **parts: str) -> tuple[list[Row], str, bool]:
        """Read all pages of one query. The last value is False when rows were left unread."""
        query = "&".join(
            f"${key}={quote(text, safe=_SAFE).replace(' ', '+')}" for key, text in parts.items()
        )
        url = f"{_TRADE}/{table}?{query}"
        rows: list[Row] = []
        for page in range(_MAX_PAGES):
            result = await self._get(f"{url}&$skip={len(rows)}" if page else url, TRADE_HOST)
            if result.status_code == 403:
                # HMRC sends one text for a query it refuses and for too many requests.
                raise UpstreamRateLimited(
                    "HMRC refused this query, or its limit of 60 requests a minute was reached. "
                    "Wait a minute and try once more. If it fails again, change the call",
                    retry_after=60,
                    upstream_status=403,
                )
            if result.status_code == 404:
                raise UpstreamRejected("HMRC refused a query as too long", upstream_status=404)
            ensure_success(result, provider="HMRC")
            reply = as_object(result.json(), context="HMRC answer")
            rows += cast("list[Row]", as_list(reply.get("value"), context="HMRC rows"))
            if "@odata.nextLink" not in reply:
                return rows, url, True
        return rows, url, False

    async def _commodities(self) -> _Commodities:
        async def build() -> _Commodities:
            rows, _, _ = await self._query(
                "CommoditySearch", select="CommoditySearchId,Description"
            )
            return await asyncio.to_thread(_Commodities, rows)

        return await self._memory.remember("commodities", build)

    async def _newest_month(self) -> int:
        async def build() -> int:
            rows, _, _ = await self._query("Date", filter="Year ge 2025")
            return max(int(row["MonthId"]) for row in rows)

        return await self._memory.remember("newest month", build)

    async def _codes(self, options: _Products) -> tuple[list[str], dict[str, JsonValue], list[str]]:
        """The filter batches for the products asked for, the codes used and a note."""
        if not options.product and not options.commodity_code:
            return [], {}, []
        names = await self._commodities()
        if options.product:
            codes, how = names.find(options.product)
        else:
            codes, how = names.shorten(options.commodity_code or []), "You gave these codes."
        clauses = names.clauses(codes)
        if unknown := [c for c in codes if not any(item.startswith(c) for item in names.items)]:
            raise InvalidOptions(f"HMRC lists no commodity code that starts with {unknown[0]}")
        batches = _batches(clauses)
        if len(batches) > _MAX_CODE_BATCHES:
            heads = Counter(code[:4] for code in codes).most_common(6)
            listed = ", ".join(f"{code} {names.names.get(code, '')[:40]}" for code, _ in heads)
            raise InvalidOptions(
                f"{options.product or 'The list'} covers {len(codes)} separate codes. Use a "
                f"commodity_code such as {listed}"
            )

        def listing(held: Sequence[str]) -> list[JsonValue]:
            return [{"code": code, "name": names.names.get(code) or None} for code in held]

        used: dict[str, JsonValue] = {
            "codes_used": listing(codes[:_SHOWN_CODES]),
            "codes_used_total": len(codes),
            "why_these_codes": how,
        }
        if options.product:
            other = [c for c in names.mentions(options.product) if not c.startswith(tuple(codes))]
            other = [c for c in other if not any(code.startswith(c) for code in codes)]
            used["other_codes_that_mention_it"] = listing(other[:_SHOWN_CODES])
        notes = [_CHAPTER_NOTE] if any(len(code) > 2 for code in codes) else []
        return batches, used, notes

    async def _summed(
        self, base: list[str], batches: list[str], group: str
    ) -> tuple[list[Row], list[str], bool]:
        """One summed row per group, for every batch of codes."""
        total = "aggregate($count as n,MonthId with min as first,MonthId with max as last)"
        replies = await asyncio.gather(
            *(
                self._query(
                    "Trade",
                    apply=f"filter({' and '.join([*base, *([f'({batch})'] if batch else [])])})"
                    f"/groupby(({group}),{total})",
                )
                for batch in batches or [""]
            )
        )
        rows = [row for reply in replies for row in reply[0]]
        return rows, [reply[1] for reply in replies], all(reply[2] for reply in replies)

    async def _trader_search(self, options: TraderSearch) -> AdapterResult:
        place = _Place.read(options.place) if options.place else None
        near = place.filter() if place else ""
        chosen = options.product or options.commodity_code
        batches, used, notes = await self._codes(options)
        newest = await self._newest_month()
        months = options.months or (None if options.name else 12 if chosen else 3)
        named: dict[int, tuple[int, Row]] = {}
        tests = [""]
        if options.name:
            named, test = await self._named(options.name)
            # A list of IDs is much faster than the name, but the API refuses a long query.
            if len(named) <= _MAX_NAMED:
                tests = [_any_trader(group) for group in _groups(named, _NAMES_AT_ONCE)]
            else:
                tests = [test.replace("CompanyName", "Trader/CompanyName")]
                if not months:
                    months = 12
                    notes.append(
                        f"{len(named):,} traders have this name, so only those with trade in the "
                        "newest 12 months are listed. Add a word of the name, or give months."
                    )
        kind = {"import": 1, "export": 2}.get(options.direction or "")
        base = [f"TradeTypeId eq {kind}"] if kind else []
        first = 201601
        if months:
            first = max(first, _months_before(newest, months - 1))
            base.append(f"MonthId ge {first}")
        period = f"{_month(first)} to {_month(newest)}"
        if place:
            base.append(f"({near})")
        with_tax_office = options.include_tax_office_addresses or options.name is not None
        if not with_tax_office:
            base.append(f"Trader/PostCode ne '{_TAX_OFFICE}'")
        columns = "TraderId"
        if place:
            columns += "".join(f",Trader/{column}" for column in _TRADER_COLUMNS[1:])
        rows: list[Row] = []
        links, whole = [f"{_TRADE}/Trader"], True
        if named or not options.name:
            # The product names are needed for the page below, so read them at the same time.
            asked = [[*base, *([f"({test})"] if test else [])] for test in tests]
            _, replies = await asyncio.gather(
                self._commodities(),
                asyncio.gather(*(self._summed(parts, batches, columns) for parts in asked)),
            )
            rows = [row for reply in replies for row in reply[0]]
            links = [link for reply in replies for link in reply[1]]
            whole = all(reply[2] for reply in replies)
        there: set[int] = set()
        if place:
            addresses: dict[int, tuple[str, str]] = {}
            for row in rows:
                who = row["Trader"]
                lines = ",".join(who.get(column) or "" for column in _TRADER_COLUMNS[1:6])
                addresses[row["TraderId"]] = (lines, who.get("PostCode") or "")
            there = place.pick(addresses)
        firms: dict[int, Row] = {}
        for row in rows:
            key = row["TraderId"]
            if (place and key not in there) or (options.name and key not in named):
                continue
            rank = named[key][0] if options.name else 0
            firm = firms.setdefault(key, {"rank": rank, "last": 0, "n": 0})
            firm["n"] += row["n"]
            firm["last"] = max(firm["last"], row["last"])
        order = sorted(
            firms, key=lambda t: (firms[t]["rank"], -firms[t]["n"], -firms[t]["last"], t)
        )
        page = order[options.offset : options.offset + options.limit]
        shown, more_links = await self._firms(page, batches, kind)
        skipped = unread_note(len(page) - len(shown), len(page), context="HMRC's list of traders")
        notes += [str(note) for note in skipped.values()]
        for facts in shown:
            facts["monthly_records_in_period"] = firms[cast(int, facts["trader_id"])]["n"]
        if not whole:
            notes.append(
                f"HMRC has more than {_MAX_PAGES * _PAGE_ROWS:,} rows for this, and only those "
                "were read. The total and order are partial. Narrow the product, place or months."
            )
        if not firms:
            notes.append(self._why_no_trader(options, period, len(named)))
        elif not page:
            notes.append(f"offset is past the last of {len(firms):,} firms.")
        else:
            notes.append(
                f"These firms traded from {period}. "
                + (
                    "The closest names come first."
                    if options.name
                    else "The most regular traders "
                    "come first, counted as one record per product, month and direction."
                )
            )
        if place and not options.name and not chosen and not options.months:
            notes.append("With only a place, 3 months are read. Give months to look further back.")
        if place:
            notes.append(place.note())
        if not with_tax_office:
            notes.append("Firms that HMRC lists under its own office address were left out.")
        data: dict[str, JsonValue] = {
            "traders": cast("list[JsonValue]", shown),
            "count": len(shown),
            "total": len(firms),
            "period": period,
            **used,
            "note": " ".join(filter(None, [*notes, _START_NOTE, _TRADE_NOTE])),
        }
        return self._result(
            data,
            [self._trader_item(facts) for facts in shown],
            [*links, *more_links],
            total=len(firms),
            offset=options.offset,
        )

    @staticmethod
    def _why_no_trader(options: TraderSearch, period: str, named: int) -> str:
        if options.name and not named:
            return f"HMRC names no trader called {options.name}. {_OTHER_NAME}."
        labels = ("product", "commodity_code", "name", "place", "direction")
        asked = ", ".join(label for label in labels if getattr(options, label))
        text = f"HMRC names no firm that fits {asked} from {period}."
        if named:
            text += f" It has {named:,} traders with this name, but none with the other filters."
        if options.months or not options.name:
            text += " Raise months to look further back."
        return text

    async def _firms(
        self, page: list[int], batches: list[str], kind: int | None
    ) -> tuple[list[dict[str, JsonValue]], list[str]]:
        """Name, address and products of the firms on one page, over all months."""
        if not page:
            return [], []
        names = await self._commodities()
        only = [f"TradeTypeId eq {kind}"] if kind else []
        # All products of 20 large firms are too much for one answer.
        size = _TRADERS_AT_ONCE if batches else _TRADERS_AT_ONCE // 2
        asked = [[f"({_any_trader(group)})", *only] for group in _groups(page, size)]
        columns = "TraderId,CommodityId,TradeTypeId"
        # The API refuses a plain filter of more than about 20 IDs.
        tests = [_any_trader(group) for group in _groups(page, _TRADERS_AT_ONCE)]
        firms, replies = await asyncio.gather(
            asyncio.gather(*(self._query("Trader", filter=test) for test in tests)),
            asyncio.gather(*(self._summed(parts, batches, columns) for parts in asked)),
        )
        who = {row["TraderId"]: row for rows, _, _ in firms for row in rows}
        held: dict[int, list[Row]] = defaultdict(list)
        for rows, _, _ in replies:
            for row in rows:
                held[row["TraderId"]].append(row)
        shown = [_trader(who[t], t) | _traded(held[t], names) for t in page if t in who]
        links = [link for _, link, _ in firms]
        return shown, [*links, *(link for _, held_links, _ in replies for link in held_links)]

    async def _named(self, name: str) -> tuple[dict[int, tuple[int, Row]], str]:
        """The traders whose name fits, how close each is, and the filter that found them."""
        tests = [_name_filter(name)]
        start = "".join(_words(name))[:4]
        if len(start) == 4 and start not in _REFUSED_WORDS:
            # Cocacola is published as Coca-Cola, so look by the first letters too.
            tests.append(f"startswith(CompanyName,'{start}')")
        replies = await asyncio.gather(*(self._query("Trader", filter=test) for test in tests))
        found: dict[int, tuple[int, Row]] = {}
        used: list[str] = []
        for test, (rows, _, _) in zip(tests, replies, strict=True):
            new = {
                row["TraderId"]: (rank, row)
                for row in rows
                if row["TraderId"] not in found
                and (rank := _name_rank(name, row["CompanyName"] or "")) is not None
            }
            if new:
                found |= new
                used.append(test)
        return found, " or ".join(used)

    async def _trader_named(self, name: str) -> tuple[Row, list[str]]:
        """The one trader that is closest to this name, and the others."""
        found, _ = await self._named(name)
        if not found:
            raise ResourceNotFound(f"HMRC names no trader called {name}. {_OTHER_NAME}")
        best = min(rank for rank, _ in found.values())
        ordered = [row for _, row in sorted(found.values(), key=lambda pair: pair[0])]
        listed = [
            f"{r['CompanyName']}, {r['PostCode']} (trader_id {r['TraderId']})" for r in ordered[:9]
        ]
        if [rank for rank, _ in found.values()].count(best) > 1:
            raise InvalidOptions(
                f"{len(found)} traders fit {name}. Use a trader_id. The closest are "
                f"{', '.join(listed)}"
            )
        return ordered[0], listed[1:]

    async def _trader_get(self, options: TraderGet) -> AdapterResult:
        if options.name:
            names, (who, others) = await asyncio.gather(
                self._commodities(), self._trader_named(options.name)
            )
        else:
            names, (rows, _, _) = await asyncio.gather(
                self._commodities(),
                self._query("Trader", filter=f"TraderId eq {options.trader_id}"),
            )
            if not rows:
                raise ResourceNotFound(f"HMRC has no trader with the ID {options.trader_id}")
            who, others = rows[0], []
        batches, used, notes = await self._codes(options)
        if others:
            notes.append(f"Other traders with this name are {', '.join(others)}.")
        key = who["TraderId"]
        replies = await asyncio.gather(
            *(
                self._query(
                    "YearlyTrade",
                    filter=f"TraderId eq {key}" + (f" and ({batch})" if batch else ""),
                    select="CommodityId,ImportMonths,ExportMonths",
                )
                for batch in batches or [""]
            )
        )
        labels = {"import": ("imported",), "export": ("exported",)}.get(
            options.direction or "", ("imported", "exported")
        )
        traded: dict[int, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
        by_year: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
        for row in (row for reply in replies for row in reply[0]):
            for label, column in (("imported", "ImportMonths"), ("exported", "ExportMonths")):
                if label in labels and (months := _named_months(row[column])):
                    traded[row["CommodityId"]][label] += months
                    for month in months:
                        by_year[str(month // 100)][label].add(row["CommodityId"])
        order = sorted(
            traded,
            key=lambda p: (
                -max(max(months) for months in traded[p].values()),
                -sum(len(months) for months in traded[p].values()),
                p,
            ),
        )

        def span(months: list[int]) -> JsonValue:
            if not months:
                return None
            months = sorted(months)
            listed: dict[str, JsonValue] = {
                "first_month": _month(months[0]),
                "last_month": _month(months[-1]),
                "months": len(months),
            }
            if options.include_months:
                listed["all_months"] = [_month(month) for month in months]
            return listed

        page = order[options.offset : options.offset + options.limit]
        products: list[JsonValue] = [
            names.item(product) | {label: span(traded[product][label]) for label in labels}
            for product in page
        ]
        if not order:
            notes.append(
                "HMRC lists this firm but shows no trade of this kind for it."
                if batches or options.direction
                else "HMRC lists this firm but shows no trade for it."
            )
        elif not page:
            notes.append(f"offset is past the last of {len(order):,} products.")
        if not all(reply[2] for reply in replies):
            notes.append("HMRC has more rows for this firm than were read. Give a product.")
        facts = _trader(who, key)
        for label in labels:
            held = [month for product in traded.values() for month in product[label]]
            facts[label.replace("ed", "s")] = (
                {
                    "first_month": _month(min(held)),
                    "last_month": _month(max(held)),
                    "products": sum(bool(product[label]) for product in traded.values()),
                }
                if held
                else None
            )
        data: dict[str, JsonValue] = {
            "trader": facts,
            "products": products,
            "count": len(products),
            "total": len(order),
            "products_by_year": {
                year: {label: len(by_year[year][label]) for label in labels}
                for year in sorted(by_year, reverse=True)
            },
            **used,
            "note": " ".join([*notes, _START_NOTE, _TRADE_NOTE]),
        }
        return self._result(
            data,
            [self._trader_item(facts)],
            [str(facts["url"]), *(reply[1] for reply in replies)],
            total=len(order),
            offset=options.offset,
            shown=len(products),
        )

    # Answers

    def _result(
        self,
        data: dict[str, JsonValue],
        items: list[Primitive],
        links: list[str],
        *,
        total: int | None = None,
        offset: int = 0,
        shown: int | None = None,
    ) -> AdapterResult:
        trade = links[0].startswith(_TRADE)
        end = offset + (len(items) if shown is None else shown)
        more = total is not None and offset < end < total
        return AdapterResult(
            data=data,
            primitives=items,
            source_urls=links,
            page=Page(total=total, next_cursor=str(end) if more else None)
            if total is not None
            else None,
            license=_TRADE_LICENSE if trade else _PAY_GAP_LICENSE,
            attribution=_TRADE_CREDIT if trade else _PAY_GAP_CREDIT,
        )

    def _employer_item(self, facts: dict[str, JsonValue]) -> Primitive:
        identifiers = {"employer_id": str(facts["employer_id"])}
        if facts["company_number"]:
            identifiers["uk_company_number"] = str(facts["company_number"])
        industries = cast("list[str]", facts["industries"])
        return Organization(
            id=f"{self.provider_id}:employer:{facts['employer_id']}",
            provider=self.provider_id,
            title=str(facts["name"]),
            name=str(facts["name"]),
            summary=f"{facts['size']} employees" if facts.get("size") else None,
            headquarters=cast("str | None", facts["address"]),
            location=cast("str | None", facts["postcode"]),
            industry=", ".join(industries) or None,
            url=cast(str, facts["url"]),
            identifiers=identifiers,
            attributes=facts,
        )

    def _trader_item(self, facts: dict[str, JsonValue]) -> Primitive:
        return Organization(
            id=f"{self.provider_id}:trader:{facts['trader_id']}",
            provider=self.provider_id,
            title=str(facts["name"]),
            name=str(facts["name"]),
            headquarters=cast("str | None", facts["address"]),
            location=cast("str | None", facts["postcode"]),
            url=cast(str, facts["url"]),
            identifiers={"hmrc_trader_id": str(facts["trader_id"])},
            attributes=facts,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [UkCompanyListsAdapter(settings, http)]
