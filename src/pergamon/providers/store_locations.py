"""Store locations of thousands of chains, read from All the Places.

All the Places is an open project that reads each brand's own store finder about once a week. Every
run posts one GeoJSON file per crawler, plus a small file that counts locations by brand, country
and crawler. So a question about one brand needs the count file and one or a few brand files.

A crawler often fails or stops early and is fine a week later. On 2026-12-19 one US brand in five
was far short. The counts of the last eight runs show which one is whole, and ``_choose`` picks it.
Some crawlers fail for months. Then the last good crawl of the past half year is read, and
``_older_runs`` finds it.

Some crawlers list the pharmacy, fuel pumps and liquor shop of one store as places of their own.
``data/store_kinds.json`` holds how many stores such a brand has, measured from the files with
``scripts/measure_store_kinds.py``. A count of chains uses those numbers.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import unicodedata
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from difflib import get_close_matches
from functools import lru_cache
from importlib import resources
from typing import Annotated, Any, Literal, cast
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    InvalidOptions,
    ResourceNotFound,
    UpstreamError,
    UpstreamResponseTooLarge,
)
from pergamon.http import HttpGateway, HttpResult, ensure_success, note_unread
from pergamon.intents.locations import _COUNTRY_ALIAS, _COUNTRY_NAMES
from pergamon.primitives import Observation, Organization, Place, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import DiskCache, Memory, free_memory
from pergamon.providers.utils import if_read, site_fields

_LIST_HOST = "data.alltheplaces.xyz"
_FILE_HOST = "alltheplaces-data.openaddresses.io"
_CODE_HOST = "raw.githubusercontent.com"
_HOSTS = (_LIST_HOST, _FILE_HOST, _CODE_HOST)
_HISTORY = f"https://{_LIST_HOST}/runs/history.json"
_RUNS = f"https://{_FILE_HOST}/runs"
# The brand list the crawlers use for categories and other spellings.
_LABELS = f"https://{_CODE_HOST}/alltheplaces/alltheplaces/master/locations/data/nsi.json"
_RECENT_RUNS = 8
_BACK_DAYS = 200  # How far back the last good crawl of a failing crawler may lie.
_OLD_DAYS = 45  # From here on an answer says that stores may have opened or closed since.
_FEWEST_OLDER = 20
_NEARLY_ALL = 0.7
_FEWER_THAN_STATED = 0.93
_FEW_OF_MAPPED = 0.6  # A crawl with fewer than this share of the stores on the map missed some.
_FIRST_PAGE = 5  # An older crawl this many times as large shows that the new ones stop early.
_DISK_DAYS = 30
_OLDER_RUNS = 4
_FIRST_FILES = date(2025, 4, 17)  # Older runs have no file per crawler.
_MAX_FILE_BYTES = 180_000_000
_KEPT_BYTES = 60_000_000
_CATALOG_BYTES = 9_000_000
_TTL_SECONDS = 21_600
_TIMEOUT_SECONDS = 40.0
_MOST_CRAWLERS = 12
_FULL_ROWS = 100
_SAME_PLACE_METERS = 200
_LICENSE = "CC0-1.0, https://creativecommons.org/publicdomain/zero/1.0/"
_TERRITORIES = {
    "PR": "Puerto Rico",
    "GU": "Guam",
    "VI": "U.S. Virgin Islands",
    "AS": "American Samoa",
    "MP": "Northern Mariana Islands",
}
_STATE_NAMES = {
    code: name.title().replace(" Of ", " of ") for name, code in US_STATES.items()
} | _TERRITORIES
# WA is Washington in the US and Western Australia in Australia.
_REGIONS = {
    "US": _STATE_NAMES,
    "CA": {
        "AB": "Alberta",
        "BC": "British Columbia",
        "MB": "Manitoba",
        "NB": "New Brunswick",
        "NL": "Newfoundland and Labrador",
        "NS": "Nova Scotia",
        "NT": "Northwest Territories",
        "NU": "Nunavut",
        "ON": "Ontario",
        "PE": "Prince Edward Island",
        "QC": "Quebec",
        "SK": "Saskatchewan",
        "YT": "Yukon",
    },
    "AU": {
        "ACT": "Australian Capital Territory",
        "NSW": "New South Wales",
        "NT": "Northern Territory",
        "QLD": "Queensland",
        "SA": "South Australia",
        "TAS": "Tasmania",
        "VIC": "Victoria",
        "WA": "Western Australia",
    },
}
_KINDS = ("amenity", "shop", "office", "tourism", "leisure", "healthcare", "craft", "man_made")
# At these, the name, phone or web address is often one person's.
_PERSONAL_KINDS = frozenset(
    "financial advisor,insurance,estate agent,lawyer,tax advisor,accountant,doctors,dentist,"
    "consulting,physiotherapist,psychotherapist".split(",")
)
# A machine at a store is a place of its own. Two crawlers name one store fuel and convenience.
_MACHINES = frozenset(
    ("atm", "charging station", "charge point", "parcel locker", "vending machine")
)
# Beside one of these, a fuel station or pharmacy of the same chain is a department of a store.
_LARGE_STORES = frozenset(
    "supermarket,wholesale,department store,general,variety store,convenience,doityourself".split(
        ","
    )
)
# What people say and what the crawlers call it. These fit a kind exactly.
_KIND_WORDS = {
    word: tuple(kinds.split("|"))
    for word, kinds in (
        pair.split("=")
        for pair in (
            "animal hospital=veterinary,apparel=clothes,auto=car,auto body=car repair,"
            "auto parts=car parts,auto repair=car repair,auto shop=car repair,barber=hairdresser,"
            "beauty supply=cosmetics|hairdresser supply,bike=bicycle,bookstore=books,"
            "car=car,car dealer=car,car dealership=car,"
            "cell phone=mobile phone,child care=kindergarten|childcare,clothing=clothes,"
            "coffee=cafe|coffee|coffee shop,coffee shop=cafe|coffee|coffee shop,"
            "day care=kindergarten|childcare,"
            "daycare=kindergarten|childcare,dispensary=cannabis,dollar store=variety store,"
            "drug store=pharmacy|chemist,drugstore=pharmacy|chemist,dry cleaner=dry cleaning,"
            "ev charging=charging station,eye doctor=optician|optometrist,eyewear=optician,"
            "fast casual=fast food|restaurant,"
            "fitness=fitness centre,flower=florist,footwear=shoes,funeral home=funeral directors,"
            "gas=fuel,gas station=fuel,glasses=optician,"
            "grocery=supermarket,grocery store=supermarket,"
            "gym=fitness centre,hair=hairdresser,hair salon=hairdresser,"
            "hardware store=hardware|doityourself,health club=fitness centre,"
            "home improvement=doityourself,jeweler=jewelry,jeweller=jewelry,laundromat=laundry,"
            "liquor=alcohol,liquor store=alcohol,mattress=bed,mechanic=car repair,"
            "movie theater=cinema,office supplies=stationery,oil change=car repair,"
            "optometrist=optician|optometrist,"
            "party=party,pawn=pawnbroker,pet store=pet,phone=mobile phone,"
            "preschool=kindergarten|childcare,real estate=estate agent,realtor=estate agent,"
            "rental car=car rental,self storage=storage rental,"
            "smoke shop=tobacco|e cigarette,sporting goods=sports,"
            "staffing=employment agency,storage=storage rental,tax preparation=tax advisor,"
            "theater=cinema,thrift=charity|second hand,tire=tyres,tire shop=tyres,"
            "truck stop=fuel,urgent care=clinic,used car=car,vape=e cigarette,vet=veterinary,"
            "veterinarian=veterinary,watch=watches,wireless=mobile phone"
        ).split(",")
    )
}
# Equipment that stands at other people's places, by its published kind. It is no chain of stores.
_EQUIPMENT = frozenset(
    "amenity/atm amenity/bicycle_parking amenity/bicycle_rental amenity/bicycle_repair_station "
    "amenity/charging_station amenity/food_sharing amenity/parcel_locker amenity/payment_terminal "
    "amenity/photo_booth amenity/public_bookcase amenity/telephone amenity/trolley_bay "
    "amenity/vending_machine amenity/waste_basket amenity/weighbridge man_made/charge_point".split()
)
# Some crawlers give no kind. These words in a name or description tell equipment.
_EQUIPMENT_WORDS = re.compile(
    r"\b(?:atms?|bitcoin|bitstop|cash machines?|charging (?:stations?|network)|lockers?|"
    r"vending|kiosks?|bookcases?|book exchange|bike ?share|artworks)\b"
)
_EATING = frozenset(
    "amenity/restaurant amenity/fast_food amenity/cafe amenity/ice_cream amenity/bar "
    "amenity/pub shop/coffee shop/pastry".split()
)
# A shop in the brand list that sells work, money or a rental and no goods, and makes of car.
_NO_RETAIL = frozenset(
    f"shop/{kind}"
    for kind in (
        "beauty bookmaker car car_repair copyshop dry_cleaning funeral_directors glaziery "
        "gold_buyer groundskeeping hairdresser laundry locksmith lottery mall massage money_lender "
        "motorcycle motorcycle_repair outpost pawnbroker pest_control plant_hire rental repair "
        "shoe_repair storage_rental tailor tattoo ticket tool_hire tractor_repair travel_agency "
        "truck truck_repair"
    ).split()
)
_MORE_RETAIL = frozenset(("amenity/pharmacy", "amenity/fuel"))
# A warehouse club or fuel station that also sells food is no restaurant chain.
_BIG_SHOPS = frozenset(
    "amenity/fuel shop/convenience shop/department_store shop/furniture shop/general "
    "shop/supermarket shop/wholesale".split()
)
_GROUPS = {
    word: group
    for group, words in {
        "retail": "retail,retailer,retailers,store,stores,shop,shops,retail store,retail stores",
        "restaurant": (
            "restaurant,restaurants,food service,foodservice,eating place,eating places,dining"
        ),
        "chain": "chain,chains,brand,brands,company,companies,all,any",
    }.items()
    for word in words.split(",")
}
_GROUP_TEXT = {
    "retail": re.compile(r"\b(?:retail\w*|stores?|shops?|supermarkets?|grocer\w*)\b"),
    "restaurant": re.compile(
        r"\b(?:restaurants?|cafes?|coffeehouses?|pizzerias?|diners?|eatery|burgers?|ice cream)\b"
    ),
}
_KIND_ENDINGS = frozenset(
    "store shop salon dealer dealership chain company agency agent office restaurant place "
    "clinic".split()
)
_ENDINGS = frozenset(
    "inc incorporated llc corp corporation co company ltd limited store stores shop shops "
    "location locations restaurant restaurants".split()
)
_CITY_WORDS = {"st": "saint", "ste": "sainte", "ft": "fort", "mt": "mount"}
_CITIES = {"nyc": "new york", "new york city": "new york", "sf": "san francisco"}
_STREET_WORDS = dict(
    pair.split("=")
    for pair in (
        "street=st,avenue=ave,av=ave,road=rd,boulevard=blvd,drive=dr,highway=hwy,parkway=pkwy,"
        "lane=ln,court=ct,place=pl,square=sq,north=n,south=s,east=e,west=w,northeast=ne,"
        "northwest=nw,southeast=se,southwest=sw"
    ).split(",")
)
_UNIT = re.compile(r"(?:,\s*|\s)(?:suite|ste|unit|space|spc|bldg|building|apt)\b.*|#.*", re.I)
_ADDRESS_END = re.compile(r"(?:^|,)\s*([^,\d]+),\s*([A-Z]{2}),?\s+(\d{5})(?:-\d{4})?\s*$")
_WEB_PLACE = re.compile(r"/([a-z]{2})/([a-z][a-z-]+)(?=/|$)")
_COLLECTED = re.compile(rb'"spider:collection_time": ?"([^"]+)"')
_BASE_NOTE = (
    "All the Places reads each brand's own store finder about once a week. A crawl can miss "
    "stores or list one twice. A brand that is not covered may still have stores."
)
_PERSONAL_NOTE = (
    "Rows with may_be_personal set to true can show one person's name, phone, email or web page."
)
_KIND_NOTE = (
    "locations counts stores. Where a chain lists the pharmacy, fuel pumps or bank machine of a "
    "store as places of their own, places_listed has all of them and locations leaves them out, "
    "as last measured in its file. It can include closed or announced places. brands.counts "
    "reads the file itself, splits it by kind and leaves those out."
)

_GROUP_KEYS = ("kind", "zip", "city", "state", "country")

Status = Literal["open", "coming_soon", "closing", "closed"]


def _fold(text: str) -> str:
    plain = text.casefold()
    if not plain.isascii():
        plain = unicodedata.normalize("NFKD", plain)
        plain = "".join(c for c in plain if not unicodedata.combining(c))
    return re.sub(r"['\u2019\u02bc`.]", "", plain).replace("&", " and ").replace("+", " plus ")


def _words(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", _fold(text)))


def _key(text: str) -> str:
    return " ".join(_words(text))


def _brand_words(text: str) -> tuple[str, ...]:
    """The words of a brand name or web address, without The, Inc and Stores."""
    if found := re.fullmatch(
        r"(?:https?://)?(?:www\.)?([\w-]+)\.(?:com|net|org|us|co)(?:/.*)?", text.strip(), re.I
    ):
        text = found[1]
    words = list(_words(text))
    while len(words) > 1 and words[-1] in _ENDINGS:
        words.pop()
    return tuple(words[1:] if len(words) > 1 and words[0] == "the" else words)


def _city(text: str) -> str:
    key = " ".join(_CITY_WORDS.get(word, word) for word in _words(text))
    for short, name in _CITIES.items():
        if key == short or key.startswith(f"{short} "):
            return name + key[len(short) :]
    return key


@lru_cache(maxsize=4096)
def _region(text: str, country: str) -> str:
    """The code of a state or province, such as TX or ON, or the plain text where none is known."""
    names, key = _REGIONS.get(_home(country), {}), _key(text)
    code = key.replace(" ", "").upper()
    if code in names:
        return code
    if names is _STATE_NAMES and key == "washington dc":
        return "DC"
    return next((c for c, name in names.items() if _key(name) == key), key)


def _state(text: str) -> str | None:
    code = _region(text, "US")
    return code if code in _STATE_NAMES else None


def _home(country: str) -> str:
    """Puerto Rico and the like are filed both as countries and as US states. Read them as US."""
    return "US" if country in _TERRITORIES else country


def _region_of(row: dict[str, JsonValue]) -> str:
    return _region(str(row["state"] or ""), str(row["country"] or ""))


def _town(row: dict[str, JsonValue]) -> str:
    """The city without its own state behind it. Some chains publish Washington, DC."""
    return _city(str(row["city"] or "")).removesuffix(f" {_city(_region_of(row))}")


def _in_city(row: dict[str, JsonValue], asked: str) -> bool:
    """Whether a place is in Toronto when someone types Toronto, Toronto ON or Toronto, Canada."""
    town = _town(row)
    if not town or not f"{asked} ".startswith(f"{town} "):
        return False
    region, country = _region_of(row), str(row["country"] or "")
    states = ("", region, _REGIONS.get(_home(country), {}).get(region, ""))
    countries = ("", country, _COUNTRY_NAMES.get(country, ""), "usa" if country == "US" else "")
    return asked[len(town) :].strip() in {_city(f"{s} {c}") for s in states for c in countries}


@dataclass(frozen=True, slots=True)
class _Kinds:
    """Names of a kind of place. ``loose`` ones also fit a longer name, as food fits fast food."""

    exact: frozenset[str]
    loose: frozenset[str] = frozenset()

    def fit(self, kind: str) -> bool:
        words = set(kind.split())
        return kind in self.exact or any(set(want.split()) <= words for want in self.loose)


def _spellings(key: str) -> list[str]:
    """One and many, such as bakeries and bakery, car washes and car wash, toy and toys."""
    found = [key, f"{key}s"]
    if key.endswith("s") and not key.endswith("ss"):
        found = [key, key[:-1]]
        found += [f"{key[:-3]}y"] if key.endswith("ies") else []
        found += [key[:-2]] if key.endswith("es") else []
    return found


def _wanted_kinds(text: str) -> _Kinds:
    key = _key(text).replace("center", "centre")
    names = _spellings(key)
    # A shoe store is filed as shoes and a bicycle shop as bicycle, but not as bicycle rental.
    goods = [
        spelled
        for name in names
        if " " in name and name.rpartition(" ")[2] in _KIND_ENDINGS
        for spelled in _spellings(name.rpartition(" ")[0])
    ]
    for name in (*names, *goods):
        if kinds := _KIND_WORDS.get(name):
            return _Kinds(frozenset(kinds))
    return _Kinds(frozenset(goods), frozenset(names))


def _agree(one: int, two: int) -> bool:
    return bool(one and two) and (min(one, two) >= 0.9 * max(one, two) or abs(one - two) <= 2)


def _choose(counts: Sequence[int]) -> int | None:
    """The place of the newest whole crawl in counts that run from newest to oldest.

    Three newest crawls that agree are right, even after a chain shrinks. Otherwise the usual
    count is the highest one that two crawls reach. A lone peak counts when it is over three
    times that, because a stopped crawl is common and a store listed three times is not.
    """
    if not any(counts):
        return None
    first = counts[:3]
    if len(first) == 3 and all(_agree(first[0], other) for other in first[1:]):
        return 0
    usual = max(
        (
            one
            for i, one in enumerate(counts)
            if any(_agree(one, two) for j, two in enumerate(counts) if i != j)
        ),
        default=0,
    )
    usual = max(counts) if max(counts) > 3 * usual else usual
    at = next(i for i, one in enumerate(counts) if _agree(one, usual) or usual < one < 1.5 * usual)
    # A crawl can list every store twice. Three newer ones that agree on half of it are right.
    for i, one in enumerate(counts[:at]):
        agreed = sum(_agree(one, other) for other in counts[:at]) >= 3
        if agreed and abs(counts[at] - 2 * one) <= 0.02 * one:
            return i
    return at


def _mapped(tables: Iterable[dict[str, dict[str, Any]]]) -> dict[str, int]:
    """How many places OpenStreetMap has of the brands that each crawler reads."""
    held: defaultdict[str, dict[str, int]] = defaultdict(dict)
    for table in tables:
        for code, facts in table.items():
            for crawlers in facts["splits"].values():
                for crawler in crawlers:
                    held[crawler].setdefault(code, facts["mapped"] or 0)
    return {crawler: sum(codes.values()) for crawler, codes in held.items()}


def _first_page_only(counts: Sequence[int], now: int, before: int, mapped: int) -> bool:
    """Whether runs that agree read only the first page of what an older run read whole.

    A crawler can also have listed far too much once, such as the mail boxes of a store. Of two
    counts the one nearer to the map is right. Without the map only a count that never moves by one
    looks like the end of a page.
    """
    if mapped:
        return abs(math.log(before / mapped)) < abs(math.log(now / mapped))
    return counts.count(now) >= 3


def _older_runs(
    series: dict[str, Sequence[int]], recent: int, mapped: dict[str, int] | None = None
) -> dict[str, int]:
    """Crawlers whose recent runs all failed, with the place of their last good run.

    ``series`` counts places by crawler from the newest run to the oldest. Recent runs that agree
    three times are right, unless an older one is five times as large and fits the map better. Then
    they only read the first page. A crawler that lives on under another name, such as with _us,
    needs no old run.
    """
    living = {_crawler_name(name)[0] for name, counts in series.items() if any(counts[:recent])}
    found = {}
    for crawler, counts in series.items():
        at, back = _choose(counts[:recent]), _choose(counts)
        if back is not None and back < recent and (before := _choose(counts[recent:])) is not None:
            if counts[recent + before] > _FIRST_PAGE * counts[back]:
                back = recent + before
        if back is None or back < recent or counts[back] < _FEWEST_OLDER:
            continue
        if at is None:
            if _crawler_name(crawler)[0] not in living:
                found[crawler] = back
            continue
        sure = sum(_agree(counts[at], other) for other in counts[:recent]) >= 3
        if counts[back] <= (_FIRST_PAGE if sure else 1.1) * counts[at]:
            continue
        places = (mapped or {}).get(crawler, 0)
        if not sure or _first_page_only(counts[:recent], counts[at], counts[back], places):
            found[crawler] = back
    return found


@dataclass(frozen=True, slots=True)
class _Split:
    """What one crawler listed of one brand in one country when its file was last measured."""

    measured: str
    places: int
    stores: int
    others: dict[str, int]  # Places of another kind at a store, such as pharmacy.

    def stores_in(self, count: int) -> int | None:
        """Stores in a count of places. Nothing when the crawler now lists something else."""
        if 0.85 <= count / self.places <= 1.15 and (
            abs(count - self.places) <= abs(count - self.stores)
        ):
            return self.stores
        return count if count <= 1.1 * self.stores else None  # Only the stores, or a new list.


@lru_cache(maxsize=1)
def _stated() -> dict[str, dict[str, JsonValue]]:
    """The number of US stores that a chain gives on its own page, by brand name."""
    text = resources.files("pergamon.data").joinpath("store_counts_stated.json").read_bytes()
    return {
        _key(brand): {"stores": stores, "as_of": as_of, "covers": covers, "url": url}
        for brand, stores, as_of, covers, url in json.loads(text)["rows"]
    }


_Splits = dict[tuple[str, str], dict[str, _Split]]


@lru_cache(maxsize=1)
def _measured_splits() -> _Splits:
    """By crawler and brand code, then by country."""
    text = resources.files("pergamon.data").joinpath("store_kinds.json").read_bytes()
    found: defaultdict[tuple[str, str], dict[str, _Split]] = defaultdict(dict)
    for crawler, code, country, measured, places, stores, others in json.loads(text)["rows"]:
        found[crawler, code][country] = _Split(measured, places, stores, others)
    return dict(found)


@dataclass(slots=True)
class _Brand:
    code: str | None  # The Wikidata number, such as Q37158. Some crawlers give none.
    name: str
    others: set[str] = field(default_factory=set)
    categories: list[str] = field(default_factory=list)
    # As filed in the brand list, such as shop/books.
    kinds: frozenset[str] = frozenset()
    description: str | None = None
    mapped: int | None = None
    # Locations by crawler and country, one number per run from newest to oldest. The country is
    # empty when the crawl gives none.
    counts: dict[tuple[str, str], list[int]] = field(default_factory=dict)
    # How many runs are recent, and the older run to read for crawlers that failed in all of them.
    recent: int = _RECENT_RUNS
    older: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Source:
    """One crawler of a brand and the run to read it from."""

    crawler: str
    run: str
    count: int
    newest: int
    usual: bool
    stores: int = 0  # The same as count, unless a store is listed as several places.
    split: _Split | None = None
    own: bool = False  # Named after the brand. Others read the list of a dealer or franchisee.


@dataclass(frozen=True, slots=True)
class _Catalog:
    runs: tuple[str, ...]
    brands: dict[str, _Brand]
    gaps: tuple[str, ...]
    recent: int = _RECENT_RUNS


@dataclass(slots=True)
class _Found:
    """The rows of one brand, before any filter, and what to say about them."""

    rows: list[dict[str, JsonValue]]
    notes: list[str]
    crawls: list[JsonValue]
    urls: list[str]
    others: Counter[str]  # Places left out, by country.


def _country_code(value: str) -> str:
    code = value.strip().upper()
    if code == "ALL":
        return "all"
    found = code if code in _COUNTRY_NAMES else _COUNTRY_ALIAS.get(value.strip().casefold())
    if not found:
        raise ValueError("Use a country such as US, Canada or GB, or all")
    return found


Country = Annotated[str, AfterValidator(_country_code)]


class _BrandOptions(BaseModel, extra="forbid", str_strip_whitespace=True):
    brand: str = Field(
        min_length=1,
        max_length=100,
        description=(
            "One chain, such as Chipotle, home depot, cvs.com or its Wikidata number Q37158. Use "
            "brands.search for a type of chain."
        ),
    )
    country: Country = Field(
        default="US",
        min_length=2,
        max_length=60,
        description="Country name or two-letter code. Use all for every country.",
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="US state as a name or two letters. Elsewhere the province as published.",
    )
    kind: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "Kind of place, such as bank, atm, fuel or pharmacy. Use it when one brand has "
            "several. by_kind in an answer lists them."
        ),
    )

    @model_validator(mode="after")
    def _known_state(self) -> _BrandOptions:
        if self.country in _TERRITORIES:
            self.state, self.country = self.country, "US"
        if self.state and self.country == "US":
            code = _state(self.state)
            if not code:
                raise ValueError("Use a US state such as Texas or TX, or set country")
            self.state = code
        return self


class BrandSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Chain name, such as Chipotle or trader joes. A type such as gym works too.",
    )
    category: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "Type of chain, such as fast food, burger, supermarket, gas station, gym, bank "
            "or self storage. Three wide types also work. retail is every chain that sells goods. "
            "restaurant is every chain that serves food, fast food and cafes included. chain is "
            "every kind. Join two with and, as in retail and restaurant."
        ),
    )
    country: Country = Field(
        default="US",
        min_length=2,
        max_length=60,
        description="Count locations in this country. Use all for every country.",
    )
    min_locations: int = Field(
        default=1, ge=1, le=1_000_000, description="Smallest number of locations in the country."
    )
    max_locations: int | None = Field(
        default=None, ge=1, le=1_000_000, description="Largest number of locations in the country."
    )
    include_equipment: bool = Field(
        default=False,
        description=(
            "Add brands of equipment at other places, such as bank machines, chargers, parcel "
            "lockers, book boxes and shared bikes. A search by name or by such a type has them "
            "anyway."
        ),
    )
    limit: int = Field(
        default=10,
        ge=1,
        le=1000,
        description=(
            "How many brands to return, the largest first. Over 100 gives short rows with the "
            "name, type and number of locations."
        ),
    )
    offset: int = Field(default=0, ge=0, le=100_000, description="How many brands to skip.")

    @model_validator(mode="after")
    def _in_order(self) -> BrandSearch:
        self.country = _home(self.country)
        if self.max_locations and self.min_locations > self.max_locations:
            raise ValueError("min_locations is larger than max_locations")
        return self


class LocationSearch(_BrandOptions):
    city: str | None = Field(
        default=None, min_length=2, max_length=80, description="City, such as Austin or Austin, TX."
    )
    zip: str | None = Field(
        default=None,
        min_length=2,
        max_length=10,
        pattern=r"^[A-Za-z0-9 -]+$",
        description="ZIP or postal code, or its first characters for the area around it.",
    )
    status: Status | None = Field(
        default=None,
        description=(
            "Leave out for places that are open or closing. coming_soon finds announced stores. "
            "Few store finders publish this."
        ),
    )
    limit: int = Field(default=20, ge=1, le=500, description="How many locations to return.")
    offset: int = Field(default=0, ge=0, le=200_000, description="How many locations to skip.")

    @model_validator(mode="before")
    @classmethod
    def _split_city(cls, data: Any) -> Any:
        """Read Austin, TX as a city and a state."""
        if isinstance(data, dict) and isinstance(city := data.get("city"), str) and "," in city:
            if _country_code(str(data.get("country") or "US")) not in ("US", "all"):
                return data
            name, _, rest = city.rpartition(",")
            if state := _state(rest):
                given = data.get("state")
                if given and _state(str(given)) != state:
                    raise ValueError("city and state name different states")
                return data | {"city": name, "state": state}
        return data


class BrandCounts(_BrandOptions):
    group_by: Literal["state", "city", "zip", "kind", "country"] = Field(
        default="state", description="What to count by. country compares every country."
    )
    limit: int = Field(default=60, ge=1, le=500, description="How many groups to return.")

    @model_validator(mode="after")
    def _whole_brand(self) -> BrandCounts:
        if self.group_by == "country" and (self.state or self.kind):
            raise ValueError("group_by country counts the whole brand. Leave out state and kind")
        return self


class BrandChanges(_BrandOptions):
    since: date | None = Field(
        default=None,
        description=(
            "Compare the newest good crawl with one on or before this date, such as 2026-06-01. "
            "Leave out for about 90 days. The earliest is 2025-04-17."
        ),
    )
    change: Literal["opened", "closed"] | None = Field(
        default=None, description="List only stores that appeared or only those that went."
    )
    limit: int = Field(default=20, ge=1, le=200, description="How many stores of each to return.")

    @field_validator("since")
    @classmethod
    def _published(cls, value: date | None) -> date | None:
        if value and value < _FIRST_FILES:
            raise ValueError(f"The earliest crawl with brand files is {_FIRST_FILES}")
        return value


def _slim(content: bytes) -> dict[str, dict[str, Any]] | None:
    """The count file as brand code to its facts. Some runs post an empty file."""
    try:
        data = json.loads(content)["data"]
    except (ValueError, KeyError, TypeError):
        return None
    return {
        row["code"]: {
            "names": [row.get(k) for k in ("atp_brand", "nsi_brand", "q_title") if row.get(k)],
            "agreed": row.get("atp_brand") == row.get("nsi_brand"),
            "description": row.get("q_description"),
            "mapped": row.get("osm_count"),
            "splits": row["atp_splits"],
        }
        for row in data
        if row.get("atp_splits")
    }


def _crawler_counts(content: bytes) -> dict[str, int]:
    """Locations by crawler, without street trees, power poles and address lists."""
    try:
        rows = json.loads(content)["results"]
    except (ValueError, KeyError, TypeError):
        return {}
    return {
        row["spider"]: row["features"]
        for row in rows
        if row["features"] and row["filename"].count("/") == 2
    }


@dataclass(slots=True)
class _Label:
    """What the brand list says about one brand code."""

    names: set[str] = field(default_factory=set)
    categories: list[str] = field(default_factory=list)
    kinds: set[str] = field(default_factory=set)


def _read_labels(content: bytes) -> dict[str, _Label]:
    """Other spellings, categories and kinds of each brand code."""
    found: defaultdict[str, _Label] = defaultdict(_Label)
    for path, group in json.loads(content)["nsi"].items():
        tree, topic, value = path.split("/", 2)
        if tree != "brands" or topic not in _KINDS:
            continue
        for item in group["items"]:
            tags = item["tags"]
            if code := tags.get("brand:wikidata"):
                label = found[code]
                label.kinds.add(f"{topic}/{value}")
                label.names.update(item.get("matchNames", []))
                label.names.update(
                    tags[k] for k in ("alt_name", "short_name", "name") if tags.get(k)
                )
                # The first two cuisines are what a chain is known for.
                for text in (value, *tags.get("cuisine", "").split(";")[:2]):
                    if text and (shown := _key(text)) not in label.categories:
                        label.categories.append(shown)
    return dict(found)


def _crawler_name(crawler: str) -> tuple[str, str]:
    """afc_urgent_care_us is Afc Urgent Care in the US. No single country at the end gives none."""
    words = crawler.split("_")
    homes = []
    while len(words) > 1 and words[-1].upper() in _COUNTRY_NAMES:
        homes.append(words.pop().upper())
    return " ".join(words).title(), _home(homes[0]) if len(homes) == 1 else ""


def _drop_old_codes(brands: dict[str, _Brand]) -> None:
    """Keep one code when a crawler gave a brand a new one. The two are never in the same run."""
    series: defaultdict[tuple[str, tuple[str, ...]], dict[str, list[bool]]] = defaultdict(dict)
    for code, brand in brands.items():
        for (crawler, _), counts in brand.counts.items():
            codes = series[crawler, _brand_words(brand.name)]
            before = codes.get(code, [False] * len(counts))
            codes[code] = [bool(a or b) for a, b in zip(before, counts, strict=True)]
    for (crawler, _), codes in series.items():
        if any(sum(run) > 1 for run in zip(*codes.values(), strict=True)):
            continue
        for code in sorted(codes, key=lambda code: codes[code], reverse=True)[1:]:
            slots = brands[code].counts
            for slot in [slot for slot in slots if slot[0] == crawler]:
                del slots[slot]
            if not slots:
                del brands[code]


def _merge(
    runs: Sequence[str],
    tables: Sequence[dict[str, dict[str, Any]]],
    crawlers: Sequence[dict[str, int]],
    labels: dict[str, _Label],
    older: dict[str, int] | None = None,
    recent: int = _RECENT_RUNS,
) -> dict[str, _Brand]:
    brands: dict[str, _Brand] = {}
    known: set[str] = set()
    seen: set[str] = set()
    for at, table in enumerate(tables):
        for code, facts in table.items():
            if code not in brands:
                label = labels.get(code, _Label())
                brand = _Brand(code, facts["names"][0] if facts["names"] else code)
                brand.others = {*facts["names"], *label.names}
                brand.categories, brand.kinds = label.categories, frozenset(label.kinds)
                brand.description, brand.mapped = facts["description"], facts["mapped"]
                brands[code] = brand
            if facts["agreed"] and facts["names"] and (at < recent or code not in seen):
                # One failed crawl called Marriott after the few places it found.
                brands[code].name = facts["names"][0]
            brands[code].others.update(facts["names"])
            for country, split in facts["splits"].items():
                for crawler, number in split.items():
                    known.add(crawler)
                    home = _crawler_name(crawler)[1] if country == "null" else _home(country)
                    slot = (crawler, home)
                    counts = brands[code].counts.setdefault(slot, [0] * len(runs))
                    counts[at] += number
        seen.update(table)
    _drop_old_codes(brands)
    # A crawler that names no brand code is a brand of its own.
    for at, table_ in enumerate(crawlers):
        for crawler, number in table_.items():
            if crawler not in known:
                name, home = _crawler_name(crawler)
                brand = brands.setdefault(crawler, _Brand(None, name))
                brand.counts.setdefault((crawler, home), [0] * len(runs))[at] = number
    for brand in brands.values():
        brand.recent = recent
        brand.older = {name: older[name] for name, _ in brand.counts if older and name in older}
    return brands


def _sources(
    brand: _Brand, country: str, runs: Sequence[str], *, unknown: bool = False
) -> list[_Source]:
    """Each crawler with places in this country, the largest first, and its newest whole run.

    ``unknown`` adds crawlers that give no country. Their files may hold places in this one.
    """
    series: dict[str, list[int]] = {}
    for (crawler, home), counts in brand.counts.items():
        if country == "all" or home == country or (unknown and not home):
            kept = series.setdefault(crawler, [0] * len(runs))
            series[crawler] = [a + b for a, b in zip(kept, counts, strict=True)]
    found: list[_Source] = []
    gone: list[_Source] = []
    for crawler, counts in series.items():
        at = _choose(counts[: brand.recent])
        back = brand.older.get(crawler)
        if back is not None and counts[back] > (counts[at] if at is not None else 0):
            at = back
        if at is None:
            continue
        split = _measured_splits().get((crawler, brand.code or ""), {}).get(country)
        stores = split.stores_in(counts[at]) if split else None
        source = _Source(
            crawler,
            runs[at],
            counts[at],
            counts[0],
            any(_agree(counts[at], n) for i, n in enumerate(counts) if i != at) or at == back,
            counts[at] if stores is None else stores,
            split,
            country != "all" and _is_own(crawler, brand.name),
        )
        (found if any(counts[: brand.recent]) else gone).append(source)
    # A crawler that ended may have a successor that lists the same stores.
    most = max((source.count for source in found), default=0)
    found += [source for source in gone if most * 2 < source.count]
    return sorted(found, key=lambda s: (-s.stores, s.crawler))


def _is_own(crawler: str, brand: str) -> bool:
    """kfc_us is KFC's own list. kbp_foods_us is the list of a company that runs some of them."""
    name, stem = "".join(_words(brand)), "".join(_words(_crawler_name(crawler)[0]))
    return bool(stem) and (stem.startswith(name[:12]) or name.startswith(stem))


def _chain_lists(sources: Sequence[_Source]) -> Sequence[_Source]:
    """Without the lists of dealers and franchisees, whose stores the chain's own list has too."""
    own = [source for source in sources if source.own]
    return own if own and own[0].stores >= _NEARLY_ALL * sources[0].stores else sources


def _used(sources: Sequence[_Source]) -> Sequence[_Source]:
    """The crawlers whose counts add up."""
    kept = _chain_lists(sources)
    return kept[:1] if _overlap(kept) else kept


def _overlap(sources: Sequence[_Source]) -> bool:
    """Whether two crawlers are so alike in size that they may list the same stores."""
    return len(sources) > 1 and sources[1].stores * 2 >= sources[0].stores > 20


def _total(sources: Sequence[_Source]) -> int:
    return sum(source.stores for source in _used(sources))


def _size(brand: _Brand, country: str, runs: Sequence[str]) -> int:
    """Locations in one country, or in each country added up."""
    homes = {home for _, home in brand.counts} if country == "all" else {country}
    return sum(_total(_sources(brand, home, runs)) for home in homes)


def _present(brand: _Brand, country: str, runs: Sequence[str]) -> bool:
    """Whether a brand has places in a country, or places whose country is not given."""
    return bool(_sources(brand, country, runs, unknown=True))


def _matches(brands: Iterable[_Brand], query: str, country: str) -> list[tuple[int, _Brand]]:
    """Brands that fit a typed name with how well: 0 and 1 exact, 2 to 4 in part, 5 by sound."""
    if re.fullmatch(r"Q\d+", query.strip(), re.I):
        return [(0, b) for b in brands if b.code == query.strip().upper()]
    asked = _brand_words(query)
    joined = "".join(asked)
    if not joined:
        return []
    found: list[tuple[int, _Brand]] = []
    spelled: defaultdict[str, list[_Brand]] = defaultdict(list)
    for brand in brands:
        own = _brand_words(brand.name)
        every = [own, *map(_brand_words, brand.others)]
        tier = None
        if joined in ("".join(own), "".join(_words(brand.name))):
            tier = 0
        elif any(joined == "".join(name) for name in every):
            tier = 1
        elif any(name[: len(asked)] == asked for name in every):
            tier = 2
        elif any(set(asked) <= set(name) for name in every):
            tier = 3
        elif len("".join(own)) > 3 and asked[: len(own)] == own:
            tier = 4
        if tier is not None:
            found.append((tier, brand))
        for name in every:
            spelled["".join(name)].append(brand)
    if any(tier < 4 for tier, _ in found):
        found = [(tier, brand) for tier, brand in found if tier < 4]
    if not found and len(joined) > 3:
        near = get_close_matches(joined, spelled, n=5, cutoff=0.84)
        alike = {id(brand): brand for name in near for brand in spelled[name]}
        found = [(5, brand) for brand in alike.values()]

    def size(brand: _Brand) -> int:
        slots = brand.counts.items()
        return sum(max(c) for (_, home), c in slots if country == "all" or home in ("", country))

    return sorted(found, key=lambda pair: (pair[0], -size(pair[1]), pair[1].name))


def _wikidata(brand: _Brand) -> str | None:
    return f"https://www.wikidata.org/wiki/{brand.code}" if brand.code else None


def _text_of(brand: _Brand) -> str:
    return f" {_key(brand.name)} {_key(brand.description or '')} "


def _is_equipment(brand: _Brand) -> bool:
    """Whether all that the brand has are machines, boxes or bikes at other people's places."""
    if brand.kinds:
        return brand.kinds <= _EQUIPMENT
    return bool(_EQUIPMENT_WORDS.search(_text_of(brand)))


def _in_group(brand: _Brand, group: str) -> bool:
    if group == "chain":
        return True
    if not brand.kinds:
        return bool(_GROUP_TEXT[group].search(_text_of(brand)))
    if group == "restaurant":
        return bool(brand.kinds & _EATING) and not brand.kinds & _BIG_SHOPS
    sells = {kind for kind in brand.kinds if kind.startswith("shop/")} | _MORE_RETAIL
    return bool(brand.kinds & sells - _NO_RETAIL)


def _split_category(category: str) -> tuple[frozenset[str], tuple[str, ...]]:
    """The wide groups and the plain types in words such as retail and restaurant chains."""
    groups, types = set(), []
    whole = _key(category)
    parts = re.split(r"\s*(?:,|/|;|&|\+|\band\b|\bor\b)\s*", category.strip(), flags=re.I)
    keys = [_key(part) for part in parts if _key(part)]
    if not any(_wide(key) for key in keys):
        return frozenset(), (whole,)
    for key in keys:
        if group := _wide(key):
            groups.add(group)
        else:
            types.append(key)
    if len(groups) + len(types) > 1:
        groups.discard("chain")
    return frozenset(groups), tuple(types)


def _wide(key: str) -> str | None:
    words = key.split()
    while len(words) > 1 and words[-1] in ("chain", "chains", "brand", "brands"):
        words.pop()
    return _GROUPS.get(" ".join(words))


def _in_category(brand: _Brand, category: str) -> bool:
    groups, types = _split_category(category)
    return any(_in_group(brand, group) for group in groups) or any(
        _of_type(brand, one) for one in types
    )


def _of_type(brand: _Brand, category: str) -> bool:
    wanted = _wanted_kinds(category)
    if brand.categories:
        return any(map(wanted.fit, brand.categories))
    text = _text_of(brand)
    return any(f" {want} " in text for want in (_key(category), *wanted.exact, *wanted.loose))


def _place(facts: dict[str, JsonValue]) -> str:
    """One text for one address. Coordinates or the row itself stand in when there is no street."""
    words = _words(_UNIT.sub("", str(facts["street"] or "")))
    if words:
        street = " ".join(_STREET_WORDS.get(word, word) for word in words)
        return f"{street}|{str(facts['zip'] or '')[:5] or _city(str(facts['city'] or ''))}"
    if facts["latitude"] is not None:
        return f"{facts['latitude']:.4f},{facts['longitude']:.4f}"
    return str(facts["id"])


class _Stores:
    """The stores read so far, to find one that a second crawler lists again."""

    def __init__(self) -> None:
        self._kept: defaultdict[str | tuple[int, int], list[dict[str, JsonValue]]]
        self._kept = defaultdict(list)

    @staticmethod
    def _keys(row: dict[str, JsonValue]) -> list[str]:
        number = f"no {row['store_number']} in {row['zip']}"
        return [_place(row), *([number] if row["store_number"] and row["zip"] else [])]

    @staticmethod
    def _square(row: dict[str, JsonValue]) -> tuple[int, int] | None:
        if row["latitude"] is None:
            return None
        return int(cast(float, row["latitude"]) * 200), int(cast(float, row["longitude"]) * 200)

    def add(self, row: dict[str, JsonValue]) -> None:
        for key in (*self._keys(row), self._square(row)):
            if key is not None:
                self._kept[key].append(row)

    def has(self, row: dict[str, JsonValue]) -> bool:
        """By address, store number or a point within 200 meters. The kind can differ."""
        if any(_alike(row, other) for key in self._keys(row) for other in self._kept.get(key, ())):
            return True
        square = self._square(row)
        return square is not None and any(
            _alike(row, other) and _meters(row, other) <= _SAME_PLACE_METERS
            for up in (-1, 0, 1)
            for side in (-1, 0, 1)
            for other in self._kept.get((square[0] + up, square[1] + side), ())
        )


def _count_stores(rows: Iterable[dict[str, JsonValue]]) -> tuple[int, Counter[str]]:
    """How many stores the rows stand for, and the places of other kinds that belong to one.

    The kind with the most addresses is the store. A pharmacy, fuel station or bank machine at
    such a store is part of it. Fuel pumps of a supermarket across the road are no store either,
    and those of a convenience chain are. Two rows of one kind at one address are one store.
    """
    rows = [row for row in rows if row["status"] in ("open", "closing")]
    addresses: defaultdict[str, set[str]] = defaultdict(set)
    for row in rows:
        addresses[str(row["kind"])].add(_place(row))
    if not addresses:
        return 0, Counter()
    main = max(addresses, key=lambda kind: (kind not in _MACHINES, len(addresses[kind]), kind))
    stores, others, seen = _Stores(), Counter[str](), set[str]()
    for row in (row for row in rows if row["kind"] == main):
        if _place(row) not in seen:
            seen.add(_place(row))
            stores.add(row)
    apart = set()
    for row in (row for row in rows if row["kind"] != main):
        department = main in _LARGE_STORES - {"convenience"} and row["kind"] not in _LARGE_STORES
        if row["kind"] in _MACHINES or department or stores.has(row):
            others[str(row["kind"])] += 1
        else:
            apart.add(_place(row))
    return len(seen | apart), others


def _alike(one: dict[str, JsonValue], two: dict[str, JsonValue]) -> bool:
    return one["kind"] == two["kind"] or not {one["kind"], two["kind"]} & _MACHINES


def _meters(one: dict[str, JsonValue], two: dict[str, JsonValue]) -> float:
    lat, lon, lat_two, lon_two = (
        cast(float, row[name]) for row in (one, two) for name in ("latitude", "longitude")
    )
    return 111_195 * math.hypot(lat - lat_two, (lon - lon_two) * math.cos(math.radians(lat)))


def _status(tags: dict[str, Any], today: str) -> Status:
    """A planned date is a day or the word yes."""
    end, start = str(tags.get("end_date") or ""), str(tags.get("opening_date") or "")
    if end:
        return "closing" if end[:1].isdigit() and end > today else "closed"
    return "coming_soon" if start and (not start[:1].isdigit() or start > today) else "open"


def _facts(feature: dict[str, Any], source: _Source) -> dict[str, JsonValue]:
    tags = {k: v for k, v in feature["properties"].items() if v not in (None, "")}
    kinds = [str(tags[k]) for k in _KINDS if k in tags]
    kind = _key(next((k for k in kinds if k != "yes"), "")) or "not stated"
    point = (feature.get("geometry") or {}).get("coordinates") or [None, None]
    if not isinstance(point[0], (int, float)):
        point = [None, None]
    country = str(tags.get("addr:country") or "").upper() or None
    state, city = tags.get("addr:state"), tags.get("addr:city")
    code, website = tags.get("addr:postcode"), tags.get("website")
    read_from = None
    if country in _TERRITORIES:
        state = country
    if country in ("US", None, *_TERRITORIES):
        if not state and (end := _ADDRESS_END.search(str(tags.get("addr:full") or ""))):
            if end[2] in _STATE_NAMES:
                city, state, code, read_from = city or end[1], end[2], code or end[3], "address"
        if not state and country and (path := _WEB_PLACE.search(urlsplit(str(website)).path)):
            if path[1].upper() in STATE_CODES:
                city = city or path[2].replace("-", " ").title()
                state, read_from = path[1].upper(), "website"
        if state and (known := _state(str(state))):
            state, country = known, country or "US"
            digits = re.search(r"\d{5}", str(code or ""))
            code = digits[0] if digits else code
    number = str(tags.get("ref") or "")
    page = urlsplit(str(tags.get("@source_uri") or ""))
    shown = {
        "brand", "name", "branch", "phone", "email", "website", "opening_hours", "start_date",
        "opening_date", "end_date", "operator", "located_in", "ref", "nsi_id", "image",
    }  # fmt: skip
    details = {
        # Everything else published, such as drive_through, delivery, atm, fax or cuisine.
        k: v
        for k, v in tags.items()
        if k not in shown and k[0] != "@" and not k.startswith(("addr:", "brand:", "nsi"))
    }
    if code and tags.get("addr:postcode", code) != code:
        details["postcode"] = tags["addr:postcode"]  # The full ZIP+4.
    return {
        "brand": tags.get("brand"),
        "name": tags.get("name"),
        "branch": tags.get("branch"),
        "kind": kind,
        "status": _status(tags, source.run[:10]),
        "street": tags.get("addr:street_address") or tags.get("addr:full"),
        "city": city,
        "state": state,
        "zip": code,
        "country": country,
        "place_read_from": read_from,
        "phone": tags.get("phone"),
        "email": tags.get("email"),
        **site_fields(website, tags.get("brand"), tags.get("name"), add_scheme=False),
        "hours": tags.get("opening_hours"),
        "opened_on": tags.get("start_date"),
        "opening_date": tags.get("opening_date"),
        "closing_date": tags.get("end_date"),
        "operator": tags.get("operator"),
        "located_in": tags.get("located_in"),
        "store_number": number if number and "/" not in number else None,
        "latitude": point[1],
        "longitude": point[0],
        "image": tags.get("image"),
        "may_be_personal": kind in _PERSONAL_KINDS,
        "details": details,
        "id": feature["id"],
        "crawl_date": source.run[:10],
        # The query part can hold a key of the store finder.
        "read_from": f"{page.scheme}://{page.netloc}{page.path}" if page.netloc else None,
    }


def _lines(packed: bytes) -> Iterable[bytes]:
    """The lines of a packed file, without holding all of it unpacked."""
    unpack, rest = zlib.decompressobj(), b""
    while packed:
        *lines, rest = (rest + unpack.decompress(packed, 1_000_000)).split(b"\n")
        yield from lines
        packed = unpack.unconsumed_tail
    yield from (rest + unpack.flush()).split(b"\n")


def _parse(
    packed: bytes, brand: _Brand, country: str, source: _Source
) -> tuple[list[dict[str, JsonValue]], Counter[str], bool, str | None]:
    """The brand's rows in a country, how many are in others, whether the file is whole and when
    the crawl read them.

    A file has one place per line. One that was cut off has no closing bracket.
    """
    whole, time = False, None
    rows, others = [], Counter[str]()
    for number, line in enumerate(_lines(packed)):
        line = line.strip().rstrip(b",")
        if not number:
            time = _COLLECTED.search(line)
        if line:
            whole = line.endswith(b"]}") and b'"Feature"' not in line[:40]
        if b'"Feature"' not in line[:40]:
            continue
        try:
            feature = json.loads(line)
        except ValueError:  # The file was cut off inside this line.
            continue
        if brand.code and feature["properties"].get("brand:wikidata") != brand.code:
            continue
        facts = _facts(feature, source)
        home = _home(str(facts["country"] or "")) or _crawler_name(source.crawler)[1]
        if country in ("all", home):
            rows.append(facts)
        else:
            others[home] += 1
    return rows, others, whole, time[1].decode() if time else None


def _changed(
    before: list[dict[str, JsonValue]], after: list[dict[str, JsonValue]]
) -> tuple[list[dict[str, JsonValue]], list[dict[str, JsonValue]]]:
    """Rows only in before and rows only in after. A row pairs by ID, address, phone or point."""
    phones = Counter(str(row["phone"]) for row in (*before, *after) if row["phone"])

    def phone(row: dict[str, JsonValue]) -> str | None:
        # A number on more than two rows is a call center.
        return f"{row['kind']} {row['phone']}" if phones[str(row["phone"])] == 2 else None

    def point(row: dict[str, JsonValue]) -> str | None:
        if row["latitude"] is None:
            return None
        return f"{row['kind']} {row['latitude']:.3f} {row['longitude']:.3f}"

    keys: tuple[Callable[[dict[str, JsonValue]], str | None], ...] = (
        lambda row: str(row["id"]),
        lambda row: f"{row['kind']} {_place(row)}",
        phone,
        point,
    )
    for key in keys:
        waiting: defaultdict[str | None, list[dict[str, JsonValue]]] = defaultdict(list)
        for row in before:
            waiting[key(row)].append(row)
        fresh = []
        for row in after:
            name = key(row)
            if name is not None and waiting.get(name):
                waiting[name].pop()
            else:
                fresh.append(row)
        before, after = [row for rows in waiting.values() for row in rows], fresh
    return before, after


def _where(row: dict[str, JsonValue]) -> tuple[str, str, str, str]:
    return (
        str(row["state"] or "~"),
        _city(str(row["city"] or "~")),
        str(row["street"] or "~"),
        str(row["id"]),
    )


def _by(rows: Iterable[dict[str, JsonValue]], name: str) -> dict[str, JsonValue]:
    return dict(Counter(str(row[name] or "not stated") for row in rows).most_common())


_NO_PLACE = "holds none of the places that the crawl counted"


class StoreLocationsAdapter(SourceAdapter):
    provider_id = "all-the-places"
    discovery_hosts = _HOSTS

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory(_TTL_SECONDS)
        self._files = Memory(_TTL_SECONDS)
        self._disk = DiskCache(settings.lakehouse_dir, "all-the-places", _DISK_DAYS)
        self._kept_bytes = 0
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="All the Places store locations",
            description=(
                "Store, restaurant and branch locations of thousands of chains, read about "
                "weekly from each brand's own store finder. Gives address, phone, website and "
                "hours. Ask here for one brand. overture-places searches every business in a box "
                "on a map instead."
            ),
            homepage="https://www.alltheplaces.xyz/",
            license=_LICENSE,
            attribution=(
                "All the Places. Categories from the Name Suggestion Index, BSD-3-Clause. Map "
                "counts from OpenStreetMap contributors."
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="brands.search",
                    summary=(
                        "Which chains have the most locations, such as the largest gym, burger, "
                        "bank or gas station chains in the US? Also shows whether one chain is "
                        "covered and how many stores it has in each country."
                    ),
                    input_model=BrandSearch,
                ),
                CapabilityDescriptor(
                    id="locations.search",
                    summary=(
                        "Where are a chain's stores in a state or city? Lists each "
                        "location with address, phone, website and opening hours."
                    ),
                    input_model=LocationSearch,
                ),
                CapabilityDescriptor(
                    id="brands.counts",
                    summary=(
                        "How many locations does this chain have in each state, city or country?"
                    ),
                    input_model=BrandCounts,
                ),
                CapabilityDescriptor(
                    id="brands.changes",
                    summary=(
                        "Which stores did a chain open or close since a date? Compares two crawls "
                        "of its store finder and lists the addresses."
                    ),
                    input_model=BrandChanges,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"brands.search", "locations.search", "brands.counts", "brands.changes"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if self._kept_bytes > _KEPT_BYTES:
            self._files, self._kept_bytes = Memory(_TTL_SECONDS), 0
        try:
            runs = await self._memory.remember("history", self._history)
            catalog = await self._catalog(runs)
            if isinstance(options, BrandSearch):
                return await asyncio.to_thread(self._search, catalog, options)
            asked = cast("LocationSearch | BrandCounts | BrandChanges", options)
            brand, notes, others = self._pick(catalog, asked)
            if brand is None:
                return self._nothing(catalog, asked, notes, others)
            if isinstance(asked, BrandChanges):
                return await self._changes(catalog, runs, brand, asked, notes)
            if isinstance(asked, BrandCounts):
                return await self._counts(catalog, brand, asked, notes)
            return await self._locations(catalog, brand, asked, notes)
        finally:
            free_memory()

    async def _get(self, url: str, max_bytes: int | None = None) -> HttpResult | None:
        """One file, or nothing when the publisher does not have it."""
        result = await self._http.get(
            url, allowed_hosts=_HOSTS, timeout_seconds=_TIMEOUT_SECONDS, max_bytes=max_bytes
        )
        if result.status_code == 404:
            return None
        ensure_success(result, provider="All the Places")
        return result

    async def _run_file(self, url: str, max_bytes: int | None = None) -> bytes | None:
        """A file of one run. It never changes, so a copy on disk is as good."""
        if (held := await asyncio.to_thread(self._disk.read, url)) is not None:
            return held
        result = await self._get(url, max_bytes)
        if result is not None and result.content:
            if result.content.lstrip()[:1] not in (b"{", b"["):
                raise UpstreamError("All the Places sent a page that is no data file")
            await asyncio.to_thread(self._disk.write, url, result.content)
        return result.content if result else None

    async def _history(self) -> tuple[str, ...]:
        """Every run with files, newest start first. A run that started earlier can end later."""
        result = await self._get(_HISTORY)
        rows = result.json() if result else None
        runs = [
            str(row["run_id"])
            for row in cast("list[dict[str, Any]]", rows if isinstance(rows, list) else [])
            if row.get("insights_url") and re.fullmatch(r"[\d-]{19}", str(row.get("run_id")))
        ]
        if not runs:
            raise UpstreamError("All the Places lists no crawl with files")
        return tuple(sorted(set(runs), reverse=True))

    async def _labels(self) -> dict[str, _Label]:
        result = await self._get(_LABELS, 60_000_000)
        if result is None:
            raise UpstreamError("The list of other brand names is not there")
        return await asyncio.to_thread(_read_labels, result.content)

    async def _catalog(self, every: tuple[str, ...], *, recent: bool = True) -> _Catalog:
        runs = every[:_RECENT_RUNS]

        async def table(run: str) -> dict[str, dict[str, Any]] | None:
            content = await self._run_file(f"{_RUNS}/{run}/stats/_insights.json", 60_000_000)
            return await asyncio.to_thread(_slim, content) if content else None

        async def crawlers(run: str) -> dict[str, int]:
            content = await self._run_file(f"{_RUNS}/{run}/stats/_results.json")
            return _crawler_counts(content) if content else {}

        async def back(
            sizes: list[dict[str, int]], held: list[dict[str, dict[str, Any]]]
        ) -> tuple[list[str], list[Any], dict[str, int]]:
            """The runs of the past half year that hold the last good crawl of some crawler."""
            first = (date.fromisoformat(runs[0][:10]) - timedelta(days=_BACK_DAYS)).isoformat()
            older = [run for run in every[_RECENT_RUNS:] if run[:10] >= first]
            counts = [*sizes, *await asyncio.gather(*map(crawlers, older))]
            names = {name for one in counts for name in one}
            good = _older_runs(
                {name: [one.get(name, 0) for one in counts] for name in names},
                len(sizes),
                await asyncio.to_thread(_mapped, held),
            )
            wanted = sorted({at for at in good.values()})
            tables = await asyncio.gather(*(table(older[at - len(sizes)]) for at in wanted))
            kept = [
                (at, older[at - len(sizes)], rows, counts[at])
                for at, rows in zip(wanted, tables, strict=True)
                if rows
            ]
            places = {at: len(sizes) + i for i, (at, *_) in enumerate(kept)}
            return (
                [run for _, run, _, _ in kept],
                [(rows, size) for _, _, rows, size in kept],
                {name: places[at] for name, at in good.items() if at in places},
            )

        async def build() -> _Catalog:
            gaps = []
            labels: dict[str, _Label] = {}
            try:
                labels = await self._memory.remember("labels", self._labels)
            except (UpstreamError, ValueError, KeyError):
                pass
            if not labels:
                note_unread()
                gaps.append(
                    "The list of categories could not be read. Types of chain are matched on "
                    "short descriptions only."
                )
            tables = await asyncio.gather(*(if_read(table(run)) for run in runs))
            found = [(run, rows) for run, rows in zip(runs, tables, strict=True) if rows]
            if not found:
                raise UpstreamError("All the Places posted no readable count file")
            if len(found) < len(runs):
                lost = [run[:10] for run, rows in zip(runs, tables, strict=True) if not rows]
                gaps.append(
                    f"The count file of crawl {', '.join(lost)} is empty or could not be read, so "
                    "it was skipped."
                )
            if not recent:
                self._kept_bytes += _CATALOG_BYTES  # Dropped with the files when many are kept.
            kept = [run for run, _ in found]
            read = [rows for _, rows in found]
            counted = await asyncio.gather(*(if_read(crawlers(run)) for run in kept))
            if None in counted:
                gaps.append("The size of each crawler could not be read for every crawl.")
            sizes = [size or {} for size in counted]
            older: dict[str, int] = {}
            if recent and len(every) > _RECENT_RUNS:
                try:
                    more, extra, older = await back(sizes, read)
                except UpstreamError:
                    note_unread()
                    gaps.append("Older crawls could not be read, so more chains may be missing.")
                else:
                    kept += more
                    read += [rows for rows, _ in extra]
                    sizes += [size for _, size in extra]
            brands = await asyncio.to_thread(_merge, kept, read, sizes, labels, older, len(found))
            return _Catalog(tuple(kept), brands, tuple(gaps), len(found))

        if recent:
            return await self._memory.remember("catalog", build)
        return await self._files.remember(f"catalog {runs[0]}", build)

    def _pick(
        self, catalog: _Catalog, asked: _BrandOptions
    ) -> tuple[_Brand | None, list[str], list[str]]:
        """The one brand that was asked for, or none with names that come near."""
        found = _matches(catalog.brands.values(), asked.brand, asked.country)
        if not found:
            return None, [f"No recent crawl covers a brand called {asked.brand}."], []
        tier, brand = found[0]
        here = [(other, b) for other, b in found if _present(b, asked.country, catalog.runs)]
        if here and (here[0][0] < 2 or here[0][0] == tier):
            tier, brand = here[0]
        names = [
            (other, f"{b.name} ({b.code or 'no Wikidata number'})")
            for other, b in here
            if b is not brand
        ]
        if here and here[0][1] is not brand:
            notes = [f"{brand.name} has no places in {asked.country}. Pick one of the others."]
            notes += filter(None, [self._elsewhere(catalog, brand, asked.country)])
            return None, notes, [name for _, name in names[:15]]
        if tier == 3 and names:
            names = [(tier, f"{brand.name} ({brand.code or 'no Wikidata number'})"), *names]
            notes = [f"Several brands have {asked.brand} in the name. Pick one."]
            return None, notes, [name for _, name in names[:15]]
        notes = []
        if tier > 1:
            notes.append(f"No brand is listed as exactly {asked.brand}. This shows {brand.name}.")
        if near := [name for other, name in names if other <= tier]:
            notes.append(f"Other brands that fit: {', '.join(near[:5])}.")
        return brand, notes, []

    def _nothing(
        self, catalog: _Catalog, asked: _BrandOptions, notes: list[str], others: list[str]
    ) -> AdapterResult:
        notes = [*notes, "Use brands.search to see which chains are covered."]
        return self._result(
            catalog,
            {"brand": None, "total": 0, "brand_matches": cast("list[JsonValue]", others)},
            notes,
            [],
            [],
            Page(total=0),
        )

    def _result(
        self,
        catalog: _Catalog,
        data: dict[str, JsonValue],
        notes: Sequence[str],
        items: Sequence[Primitive],
        urls: Sequence[str],
        page: Page | None = None,
    ) -> AdapterResult:
        newest = catalog.runs[0]
        said = " ".join(dict.fromkeys([*notes, *catalog.gaps, _BASE_NOTE]))
        return AdapterResult(
            data={**data, "newest_crawl": newest[:10], "note": said},
            primitives=list(items),
            source_urls=[*urls, f"{_RUNS}/{newest}/stats/_insights.json", _HISTORY],
            page=page,
        )

    @staticmethod
    def _head(brand: _Brand) -> dict[str, JsonValue]:
        return {
            "brand": brand.name,
            "wikidata_id": brand.code,
            "description": brand.description,
            "categories": cast("list[JsonValue]", brand.categories),
            "kinds": cast("list[JsonValue]", sorted(brand.kinds)),
        }

    @staticmethod
    def _doubts(brand: _Brand, runs: Sequence[str], sources: Sequence[_Source]) -> list[str]:
        """What makes a count look wrong, in plain words."""
        notes = []
        # A crawler with one place in fifty changes no answer.
        sources = _chain_lists(sources)
        main = [s for s in sources[:_MOST_CRAWLERS] if s.count * 50 >= _total(sources)]
        for source in main:
            if source.run != runs[0]:
                notes.append(
                    f"The crawl of {runs[0][:10]} found {source.newest:,} places with "
                    f"{source.crawler}, which looks wrong beside other recent crawls. This uses "
                    f"the crawl of {source.run[:10]} with {source.count:,}."
                )
                age = date.fromisoformat(runs[0][:10]) - date.fromisoformat(source.run[:10])
                if age.days > _OLD_DAYS:
                    notes.append(
                        f"No good crawl of {source.crawler} is newer, so stores may have opened "
                        "or closed since."
                    )
            if not source.usual and source.count > 5:
                notes.append(
                    f"No other recent crawl of {source.crawler} found a similar number, so "
                    f"{source.count:,} may be too low or too high."
                )
        # The map counts the fuel pumps of a store apart too.
        listed = sum(source.count for source in _sources(brand, "all", runs))
        every = max(_size(brand, "all", runs), listed)
        if brand.mapped and brand.mapped > 50 and every < _FEW_OF_MAPPED * brand.mapped:
            notes.append(
                f"OpenStreetMap has {brand.mapped:,} places of this brand worldwide and the crawls "
                f"have {every:,}, so stores may be missing here. The map can list the shop and the "
                "pumps of one store apart."
            )
        return notes

    def _search(self, catalog: _Catalog, options: BrandSearch) -> AdapterResult:
        notes: list[str] = []
        found: list[tuple[int, _Brand]] = [(0, brand) for brand in catalog.brands.values()]
        named = False
        if options.query:
            found = _matches(catalog.brands.values(), options.query, options.country)
            here = [m for m in found if _present(m[1], options.country, catalog.runs)]
            kinds = _wanted_kinds(options.query)
            wide = _split_category(options.query)[0]
            labels = {label for brand in catalog.brands.values() for label in brand.categories}
            typed: list[tuple[int, _Brand]] = []
            # The Gym Group has no gyms in the US, so there gym means the type.
            if not here or (here[0][0] > 1 and (wide or (kinds.exact | kinds.loose) & labels)):
                typed = [(0, b) for b in catalog.brands.values() if _in_category(b, options.query)]
                typed = [t for t in typed if _present(t[1], options.country, catalog.runs)]
            named = not typed
            if typed:
                notes.append(f"{options.query} was read as a type of chain.")
            elif here and found[0][0] < 2 <= here[0][0]:
                notes.append(f"{found[0][1].name} has no places in {options.country}.")
            found = typed or found
        if options.category:
            found = [(tier, b) for tier, b in found if _in_category(b, options.category)]
        asked_types = [
            one
            for text in (options.query, options.category)
            if text
            for one in _split_category(text)[1]
        ]
        # Someone who asks for ATMs or parcel lockers wants them.
        wants_equipment = (
            named
            or options.include_equipment
            or any(
                _is_equipment(brand) and _of_type(brand, one)
                for one in asked_types
                for _, brand in found
            )
        )
        equipment: list[_Brand] = []
        if not wants_equipment:
            equipment = [b for _, b in found if _is_equipment(b)]
            found = [(tier, b) for tier, b in found if not _is_equipment(b)]
        if not found:
            asked = " and ".join(t for t in (options.query, options.category) if t)
            notes.append(
                f"No covered brand fits {asked}. Try another spelling or a type such as fast food, "
                "supermarket, hotel or bank."
            )
        counted = [(t, b, _size(b, options.country, catalog.runs)) for t, b in found]
        most = options.max_locations or 10**9
        # A name that fits is shown even when its crawler gives no country and so no count.
        any_size = named and options.min_locations == 1 and not options.max_locations
        kept = [
            row
            for row in counted
            if options.min_locations <= row[2] <= most
            or (any_size and _present(row[1], options.country, catalog.runs))
        ]
        lost = (
            0
            if named
            else sum(
                not size and _present(brand, options.country, catalog.runs)
                for _, brand, size in counted
            )
        )
        if not named and options.min_locations > 1:
            notes += self._too_few_crawled(catalog, options, counted)
        if equipment:
            sized = sorted(equipment, key=lambda b: -_size(b, options.country, catalog.runs))
            large = [
                b.name
                for b in sized
                if options.min_locations <= _size(b, options.country, catalog.runs) <= most
            ]
            if large:
                notes.append(
                    f"Left out {len(large):,} brands of equipment at other places, such as "
                    f"{', '.join(large[:3])}. Set include_equipment to true to add them."
                )
        if lost:
            notes.append(
                f"Left out {lost:,} brands whose crawlers give no country. Set country to all to "
                "see them."
            )
        if found and not kept:
            names = ", ".join(b.name for _, b in found[:5])
            notes.append(
                f"The filters leave out every match, such as {names}. Set country to all or change "
                "min_locations and max_locations."
            )
        kept.sort(key=lambda row: (row[0] if named else 0, -row[2], row[1].name, str(row[1].code)))
        shown = kept[options.offset : options.offset + options.limit]
        if kept and not shown:
            notes.append(f"offset is past the last of {len(kept)} brands.")
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        short = options.limit > _FULL_ROWS
        if short and shown:
            notes.append("Rows are short because limit is over 100. A smaller limit adds details.")
        unknown = sum(not brand.kinds for _, brand, _ in shown)
        if unknown and not named:
            notes.append(
                f"{unknown:,} of these have no published kind (kinds is empty), so check that they "
                "are the chains you want."
            )
        wide = _split_category(options.category or options.query or "")[0]
        if not named and "retail" in wide:
            notes.append(
                "retail leaves out makes of car, repair, rental and personal services. Ask for "
                "car dealer or another type to see those."
            )
        for tier, brand, size in shown:
            facts = (
                self._short_facts(catalog, brand, size, options.country)
                if short
                else self._brand_facts(catalog, brand, size, options.country)
            )
            if named:
                facts["matched_on"] = ("name", "other_name", "start_of_name", "part_of_name",
                                       "start_of_query", "similar_spelling")[tier]  # fmt: skip
            rows.append(facts)
            known = (
                f"{size:,} locations in {options.country}"
                if size
                else "The number of locations by country is not known"
            )
            _, stated = self._stated_by(brand, size, options.country)
            items.append(
                Organization(
                    id=f"{self.provider_id}:brand:{brand.code or brand.name}",
                    provider=self.provider_id,
                    title=brand.name,
                    name=brand.name,
                    summary=". ".join(filter(None, [known, stated])),
                    description=brand.description,
                    industry=", ".join(brand.categories) or None,
                    url=_wikidata(brand),
                    identifiers={"wikidata": brand.code} if brand.code else {},
                    attributes=facts,
                )
            )
        if rows:
            notes.append(_KIND_NOTE)
        end = options.offset + len(shown)
        return self._result(
            catalog,
            {"brands": rows, "count": len(rows), "total": len(kept), "country": options.country},
            notes,
            items,
            [],
            Page(total=len(kept), next_cursor=str(end) if shown and end < len(kept) else None),
        )

    def _too_few_crawled(
        self, catalog: _Catalog, options: BrandSearch, counted: Sequence[tuple[int, _Brand, int]]
    ) -> list[str]:
        """Chains under the wanted size only because their crawl found few of their stores."""
        short = [
            (brand, size)
            for _, brand, size in counted
            if 0 < size < options.min_locations <= (brand.mapped or 0)
            and size < _FEW_OF_MAPPED * (brand.mapped or 0)
            # The map counts the whole world, so the chain must be one of this country.
            and size > 0.8 * _size(brand, "all", catalog.runs)
        ]
        if not short:
            return []
        short.sort(key=lambda row: -(row[0].mapped or 0))
        names = ", ".join(
            f"{brand.name} ({size:,} crawled, {brand.mapped:,} on the map)"
            for brand, size in short[:8]
        )
        return [
            f"Left out {len(short):,} chains whose crawl found fewer than "
            f"{options.min_locations:,} stores although OpenStreetMap has more, such as {names}. "
            "The map can list the shop and the pumps of one store apart, so check these on their "
            "own websites."
        ]

    def _short_facts(
        self, catalog: _Catalog, brand: _Brand, size: int, country: str
    ) -> dict[str, JsonValue]:
        sources = _sources(brand, country, catalog.runs, unknown=not size)
        stated, other = self._stated_by(brand, size, country)
        return {
            "brand": brand.name,
            "wikidata_id": brand.code,
            "categories": cast("list[JsonValue]", brand.categories),
            "kinds": cast("list[JsonValue]", sorted(brand.kinds)),
            "locations": size or None,
            **self._listed(sources),
            "country": country,
            "crawl_dates": cast("list[JsonValue]", sorted({s.run[:10] for s in sources})),
            **({"stated_by_chain": stated} if stated else {}),
            "has_warnings": bool(self._doubts(brand, catalog.runs, sources) or other),
        }

    @staticmethod
    def _stated_by(
        brand: _Brand, size: int, country: str
    ) -> tuple[dict[str, JsonValue] | None, str]:
        """The number the chain gives itself, and a sentence if it is not the one crawled."""
        stated = _stated().get(_key(brand.name)) if country == "US" and size else None
        if not stated:
            return None, ""
        number = cast("int", stated["stores"])
        said = f"The chain itself states {number:,} stores ({stated['covers']}, {stated['as_of']})"
        if size < _FEWER_THAN_STATED * number:
            return stated, f"{said}, so stores are missing here."
        # More than 600 stores fits 650 of them.
        if number < _FEWER_THAN_STATED * size and "more than" not in str(stated["covers"]):
            return stated, (
                f"{said}, fewer than the {size:,} crawled. The crawl may list closed stores or "
                "other places too. Give both numbers."
            )
        return stated, ""

    def _brand_facts(
        self, catalog: _Catalog, brand: _Brand, size: int, country: str
    ) -> dict[str, JsonValue]:
        sources = _sources(brand, country, catalog.runs, unknown=not size)
        warnings = self._doubts(brand, catalog.runs, sources)
        unknown = _size(brand, "", catalog.runs)
        if country != "all" and unknown * 50 > size:
            warnings.append(
                f"{unknown:,} places give no country and are not counted in {country}. They can be "
                "anywhere. brands.counts reads their addresses."
            )
        lists = _chain_lists(sources)
        if left := [source.crawler for source in sources if source not in lists]:
            warnings.append(
                f"Not added: {', '.join(left)}, the list of a dealer or franchisee. The chain's "
                "own list should have these stores too."
            )
        if country != "all" and _overlap(lists):
            warnings.append(
                f"{lists[0].crawler} and {lists[1].crawler} may list the same stores, so only "
                "the larger is counted. Use brands.counts for a count without doubles."
            )
        stated, other = self._stated_by(brand, size, country)
        if other:
            warnings.append(other)
        used = {source.crawler for source in sources}
        shown = [*range(catalog.recent), *sorted({at for at in brand.older.values()})]
        others: Counter[str] = Counter()
        for source in _used(sources):
            if source.split and source.stores < source.count:
                others.update(source.split.others)
        if others:
            measured = min(s.split.measured for s in sources if s.split)
            warnings.append(
                f"locations counts stores as last measured on {measured}. The crawl also lists "
                "places at those stores: "
                + ", ".join(f"{name} {number:,}" for name, number in others.most_common())
                + "."
            )
        for source in sources:
            if source.split and source.split.stores_in(source.count) is None:
                warnings.append(
                    f"{source.crawler} listed one store as several places when it was measured on "
                    f"{source.split.measured}, and its number has changed since. locations may "
                    "count a store more than once. brands.counts reads the file and gives stores."
                )
        recent = [
            sum(
                counts[at]
                for (crawler, home), counts in brand.counts.items()
                if crawler in used and (country == "all" or home == (country if size else ""))
            )
            for at in shown
        ]
        return {
            **self._head(brand),
            "locations": size or None,
            **self._listed(sources),
            "country": country,
            "crawl_dates": cast("list[JsonValue]", sorted({s.run[:10] for s in sources})),
            "found_by_recent_crawls": [
                {"crawl_date": catalog.runs[at][:10], "locations": number}
                for at, number in zip(shown, recent, strict=True)
            ],
            "countries": self._countries(catalog, brand)[:10],
            "openstreetmap_places_worldwide": brand.mapped,
            **({"stated_by_chain": stated} if stated else {}),
            "crawlers": [source.crawler for source in sources],
            "warnings": cast("list[JsonValue]", warnings),
            "wikidata_url": _wikidata(brand),
        }

    @staticmethod
    def _listed(sources: Sequence[_Source]) -> dict[str, JsonValue]:
        """Every place the crawls list, when that is more than the number of stores."""
        used = _used(sources)
        listed = sum(source.count for source in used)
        return {"places_listed": listed} if listed > sum(s.stores for s in used) else {}

    @staticmethod
    def _countries(catalog: _Catalog, brand: _Brand) -> list[JsonValue]:
        homes = {home for _, home in brand.counts if home}
        rows: list[dict[str, JsonValue]] = [
            {
                "country": home,
                "country_name": _COUNTRY_NAMES.get(home),
                "locations": _size(brand, home, catalog.runs),
            }
            for home in homes
        ]
        rows.sort(key=lambda row: (-cast(int, row["locations"]), str(row["country"])))
        return cast("list[JsonValue]", [row for row in rows if row["locations"]])

    async def _file(self, source: _Source) -> bytes | str:
        """The packed file, or why there is none."""
        url = f"{_RUNS}/{source.run}/output/{source.crawler}.geojson"

        async def read() -> bytes | str:
            try:
                content = await self._run_file(url, _MAX_FILE_BYTES)
            except UpstreamResponseTooLarge:
                return "is too large to read here. Set country to one country to try another crawl"
            if content is None:
                raise ResourceNotFound("is gone")  # Not kept, so a later call asks again.
            if content and b'"FeatureCollection"' not in content[:200]:
                raise UpstreamError(f"All the Places sent no list of places at {url}")
            if source.count and b'"Feature"' not in content:
                raise ResourceNotFound(_NO_PLACE)
            packed = await asyncio.to_thread(zlib.compress, content, 1)
            self._kept_bytes += len(packed)
            return packed

        try:
            return await self._files.remember(url, read)
        except ResourceNotFound as exc:
            return exc.message

    async def _rows(
        self,
        catalog: _Catalog,
        brand: _Brand,
        country: str,
        *,
        doubts: bool = True,
        whole: bool = False,
    ) -> _Found:
        """Every row of a brand in a country from its crawlers, without doubles between them.

        With ``whole``, one file without its places is an error, as in a comparison of two crawls.
        Every store of that file would look opened or closed.
        """
        sources = _sources(brand, country, catalog.runs, unknown=True)
        notes = self._doubts(brand, catalog.runs, sources) if doubts else []
        if len(sources) > _MOST_CRAWLERS:
            left = sum(source.count for source in sources[_MOST_CRAWLERS:])
            notes.append(
                f"This brand has {len(sources)} crawlers here. The {_MOST_CRAWLERS} largest were "
                f"read, which leaves out {left:,} places. Set country to see one country in full."
            )
            sources = sources[:_MOST_CRAWLERS]
        files = await asyncio.gather(*map(self._file, sources), return_exceptions=True)
        errors = [file for file in files if isinstance(file, BaseException)]
        for error in errors:
            if whole or len(errors) == len(files) or not isinstance(error, UpstreamError):
                raise error
            note_unread(errors=[error])
        rows: list[dict[str, JsonValue]] = []
        others: Counter[str] = Counter()
        seen = _Stores()
        crawls: list[JsonValue] = []
        doubles = 0
        for source, packed in zip(sources, files, strict=True):
            if isinstance(packed, BaseException):
                notes.append(
                    f"The places of {source.crawler} are missing. Its file could not be read just "
                    "now."
                )
                continue
            fault = packed if isinstance(packed, str) else None
            if isinstance(packed, bytes):
                read, away, ended, time = await asyncio.to_thread(
                    _parse, packed, brand, country, source
                )
                others += away
                if source.count and not read and not away:
                    fault = _NO_PLACE  # Such as a file that stops before the first of the brand.
            if fault:
                if whole:
                    large = fault.startswith("is too large")
                    raise (UpstreamResponseTooLarge if large else UpstreamError)(
                        f"The two crawls cannot be compared. The file of {source.crawler} from "
                        f"{source.run[:10]} {fault}. Try another date in since, or try again later."
                    )
                if fault == _NO_PLACE:
                    note_unread()
                notes.append(
                    f"The places of {source.crawler} are missing. Its file from {source.run[:10]} "
                    f"{fault}."
                )
                continue
            # A file with one place in fifty changes no answer.
            if not ended and len(read) * 50 >= len(rows):
                notes.append(
                    f"The file of {source.crawler} from {source.run[:10]} stops early, so stores "
                    "are missing."
                )
            fresh = [row for row in read if not seen.has(row)] if rows else read
            doubles += len(read) - len(fresh)
            rows += fresh
            if len(sources) > 1:
                for row in fresh:
                    seen.add(row)
            crawls.append(
                {
                    "crawler": source.crawler,
                    "crawl_date": source.run[:10],
                    "store_finder_read_at": time,
                    "locations": len(read),
                    "file_is_whole": ended,
                }
            )
        if sources and not crawls:
            note_unread()  # Without any file, no place is no finding.
        if doubles:
            notes.append(f"Places listed by two crawlers and counted once: {doubles:,}.")
        if lost := others.pop("", 0):
            notes.append(f"Places left out because they give no country: {lost:,}.")
        urls = [f"{_RUNS}/{s.run}/output/{s.crawler}.geojson" for s in sources]
        if not rows and len(crawls) == len(sources):
            notes.append(f"No crawl lists a place of {brand.name} in {country}.")
        return _Found(rows, notes, crawls, urls, others)

    @staticmethod
    def _filter(
        rows: list[dict[str, JsonValue]], asked: _BrandOptions, notes: list[str]
    ) -> list[dict[str, JsonValue]]:
        """Keep rows that fit. Say what each filter costs when nothing is left."""
        status = city = code = None
        if isinstance(asked, LocationSearch):
            status, city, code = asked.status, asked.city, asked.zip
        wanted = ("open", "closing") if status is None else (status,)
        if status is None and len(rows) > 5 and all(row["status"] == "closed" for row in rows):
            wanted = ("closed",)
            notes.append(
                "The crawl marks every place of this brand as closed. That is more likely a "
                "mistake than a closed chain, so they are listed."
            )
        tests: list[tuple[str, Callable[[dict[str, JsonValue]], bool]]] = [
            ("status", lambda row: row["status"] in wanted)
        ]
        if asked.state:
            state = asked.state
            tests.append(
                ("state", lambda row: _region_of(row) == _region(state, str(row["country"] or "")))
            )
        if asked.kind:
            kinds = _wanted_kinds(asked.kind)
            tests.append(("kind", lambda row: kinds.fit(str(row["kind"]))))
        if city:
            name = _city(city)
            tests.append(("city", lambda row: _in_city(row, name)))
        if code:
            start = re.sub(r"\W", "", code).upper()
            if len(start) > 5 and (
                asked.country == "US" or re.fullmatch(r"\d{5}-\d{4}", code.strip())
            ):
                start = start[:5]
                notes.append(f"The ZIP code was read as {start}.")
            tests.append(
                (
                    "zip",
                    lambda row: re.sub(r"\W", "", str(row["zip"] or "")).upper().startswith(start),
                )
            )
        kept = [row for row in rows if all(test(row) for _, test in tests)]
        away = Counter(str(row["status"]) for row in rows if row["status"] not in wanted)
        if status is None and away:
            shown = " and ".join(f"{n:,} {name.replace('_', ' ')}" for name, n in away.items())
            notes.append(f"Left out {shown}. Set status in locations.search to list them.")
        if asked.state and (blank := sum(row["state"] is None for row in rows)):
            notes.append(f"Places that give no state: {blank:,}. {asked.state} may be short.")
        if len({_place(row) for row in kept}) < 0.9 * len(kept):
            notes.append(
                "Several rows share an address, such as chargers at one site or people in one "
                "office. addresses counts each address once."
            )
        if rows and not kept:
            for label, test in tests:
                if not any(map(test, rows)):
                    notes.append(f"None of the {len(rows):,} places fits the {label} filter.")
            if all(any(map(test, rows)) for _, test in tests):
                notes.append("Each filter fits some places, but no place fits all of them.")
            if asked.kind:
                notes.append(f"Kinds here: {', '.join(_by(rows, 'kind'))}.")
            if asked.state and not any(map(dict(tests)["state"], rows)):
                listed = [f"{name} {n:,}" for name, n in list(_by(rows, "state").items())[:8]]
                notes.append(f"States here: {', '.join(listed)}.")
            if city:
                near = get_close_matches(
                    _city(city), {_town(row) for row in rows if row["city"]}, n=3, cutoff=0.8
                )
                if near and near[0] != _city(city):
                    notes.append(f"Cities spelled like that: {', '.join(n.title() for n in near)}.")
        return kept

    def _elsewhere(
        self, catalog: _Catalog, brand: _Brand, country: str, others: Counter[str] | None = None
    ) -> str | None:
        """Where the brand is when the asked country has nothing, or how many are abroad."""
        if country == "all":
            return None
        rows = cast("list[dict[str, Any]]", self._countries(catalog, brand)) or [
            {"country": home, "locations": n} for home, n in (others or Counter()).most_common()
        ]
        away = [row for row in rows if row["country"] != country]
        if not away:
            return None
        listed = ", ".join(f"{row['country']} {row['locations']:,}" for row in away[:6])
        return f"Other countries have places too: {listed}. Set country to see them."

    async def _locations(
        self, catalog: _Catalog, brand: _Brand, asked: LocationSearch, notes: list[str]
    ) -> AdapterResult:
        found = await self._rows(catalog, brand, asked.country)
        notes = [*notes, *found.notes]
        kept = self._filter(found.rows, asked, notes)
        if not (asked.state or asked.city or asked.zip) or not kept:
            notes += filter(None, [self._elsewhere(catalog, brand, asked.country, found.others)])
        kinds = _by(kept, "kind")
        if len(kinds) > 1:
            notes.append("Several kinds of place are included. Set kind to keep one.")
        kept.sort(key=_where)
        shown = kept[asked.offset : asked.offset + asked.limit]
        if kept and not shown:
            notes.append(f"offset is past the last of {len(kept):,} places.")
        if any(row["may_be_personal"] for row in shown):
            notes.append(_PERSONAL_NOTE)
        if any(row["place_read_from"] for row in shown):
            notes.append("place_read_from says the city or state was read from other text.")
        end = asked.offset + len(shown)
        return self._result(
            catalog,
            {
                **self._head(brand),
                "locations": cast("list[JsonValue]", shown),
                "count": len(shown),
                "total": len(kept),
                "addresses": len({_place(row) for row in kept}),
                "by_kind": kinds,
                "by_status": _by(found.rows, "status"),
                "crawls": found.crawls,
            },
            notes,
            [self._item(brand, row) for row in shown],
            found.urls,
            Page(total=len(kept), next_cursor=str(end) if shown and end < len(kept) else None),
        )

    def _item(self, brand: _Brand, row: dict[str, JsonValue], label: str | None = None) -> Place:
        spot = row["branch"] or row["city"] or row["street"] or row["name"]
        parts = [row[k] for k in ("street", "city", "state", "zip", "country")]
        return Place(
            id=f"{self.provider_id}:location:{row['id']}",
            provider=self.provider_id,
            title=f"{brand.name}, {spot}" if spot else brand.name,
            name=str(row["name"] or brand.name),
            latitude=cast("float | None", row["latitude"]),
            longitude=cast("float | None", row["longitude"]),
            address=", ".join(str(part) for part in parts if part) or None,
            place_type=str(row["kind"]),
            url=cast("str | None", row["website"] or row["web_page"]),
            labels=[label] if label else [],
            updated_at=datetime.fromisoformat(f"{row['crawl_date']}T00:00:00+00:00"),
            identifiers={"wikidata": brand.code} if brand.code else {},
            attributes=row,
        )

    async def _counts(
        self, catalog: _Catalog, brand: _Brand, asked: BrandCounts, notes: list[str]
    ) -> AdapterResult:
        groups: list[dict[str, JsonValue]] = []
        data: dict[str, JsonValue] = {**self._head(brand), "group_by": asked.group_by}
        read_at = catalog.runs[0][:10]
        if asked.group_by == "country":
            groups = cast("list[dict[str, JsonValue]]", self._countries(catalog, brand))
        if groups:
            if unknown := _size(brand, "", catalog.runs):
                groups.append({"country": None, "country_name": None, "locations": unknown})
            sources = _sources(brand, "all", catalog.runs)
            notes = [*notes, *self._doubts(brand, catalog.runs, sources), _KIND_NOTE]
            total = sum(cast(int, group["locations"]) for group in groups)
            urls: list[str] = []
            read_at = min((source.run[:10] for source in sources), default=read_at)
        else:
            # A crawler that gives no country at all needs its file read.
            country = "all" if asked.group_by == "country" else asked.country
            found = await self._rows(catalog, brand, country)
            read_at = min(
                (str(cast("dict[str, JsonValue]", c)["crawl_date"]) for c in found.crawls),
                default=read_at,
            )
            notes, urls = [*notes, *found.notes], found.urls
            kept = self._filter(found.rows, asked, notes)
            total = len(kept)
            notes += filter(None, [self._elsewhere(catalog, brand, country, found.others)])
            groups = self._grouped(kept, asked.group_by, by_country=country == "all")
            data |= {
                "country": country,
                "addresses": len({_place(row) for row in kept}),
                "by_kind": _by(kept, "kind"),
                "crawls": found.crawls,
            }
            stores, inside = _count_stores(kept)
            data["stores"] = stores
            if len(cast("dict[str, JsonValue]", data["by_kind"])) > 1:
                notes.append(
                    "Several kinds of place are counted. Set kind to count one. stores counts "
                    f"each store once, without {inside.total():,} places of another kind at one."
                )
        if len(groups) > asked.limit:
            notes.append(f"Shows the {asked.limit} largest of {len(groups):,} groups.")
        shown = groups[: asked.limit]
        return self._result(
            catalog,
            {
                **data,
                "groups": cast("list[JsonValue]", shown),
                "total_groups": len(groups),
                "total": total,
            },
            notes,
            [
                Observation(
                    id=f"{self.provider_id}:count:{brand.code or brand.name}:{asked.country}:"
                    f"{asked.group_by}:"
                    + "|".join(str(group[k]) for k in _GROUP_KEYS if k in group),
                    provider=self.provider_id,
                    title=f"{brand.name} in {self._group_name(group, asked.group_by)}: "
                    f"{group['locations']:,}",
                    metric="locations",
                    value=group["locations"],
                    unit="locations",
                    observed_at=datetime.fromisoformat(f"{read_at}T00:00:00+00:00"),
                    dimensions={"brand": brand.name, **group},
                )
                for group in shown
            ],
            urls,
            Page(total=len(groups)),
        )

    @staticmethod
    def _group_name(group: dict[str, JsonValue], by: str) -> str:
        parts = [group.get(by), *(group.get(k) for k in ("state", "country") if k != by)]
        return ", ".join(str(part) for part in parts if part) or f"no {by} stated"

    @staticmethod
    def _grouped(
        rows: list[dict[str, JsonValue]], by: str, *, by_country: bool
    ) -> list[dict[str, JsonValue]]:
        """Counts by one field. Over all countries, WA in the US and WA in Australia stay apart."""
        sets: defaultdict[tuple[str, str, str], list[dict[str, JsonValue]]] = defaultdict(list)
        for row in rows:
            state = _region_of(row)
            value = state if by == "state" else _town(row) if by == "city" else str(row[by] or "")
            country = _home(str(row["country"] or "")) if by_country and by != "kind" else ""
            sets[value, state if by == "city" else "", country].append(row)
        groups: list[dict[str, JsonValue]] = []
        for (value, state, country), members in sets.items():
            # Fort Worth and FT WORTH are one city. Show the spelling used most.
            common = Counter(cast("str | None", row[by]) for row in members).most_common(1)[0][0]
            names = _REGIONS.get(_home(str(members[0]["country"] or "")), {})
            group: dict[str, JsonValue] = {by: country or common if by == "country" else common}
            if by == "city":
                group["state"] = state or None
            if by == "state" and value in names:
                group |= {"state": value, "state_name": names[value]}
            if by_country and by == "country":
                group["country_name"] = _COUNTRY_NAMES.get(country)
            elif country:
                group["country"] = country
            group["locations"] = len(members)
            group["addresses"] = len({_place(row) for row in members})
            group["percent"] = round(100 * len(members) / len(rows), 1)
            groups.append(group)
        groups.sort(key=lambda g: (-cast(int, g["locations"]), str(g[by]), str(g.get("state"))))
        return groups

    @staticmethod
    def _then(past: _Catalog, brand: _Brand, country: str) -> _Brand | None:
        """The same brand in older crawls. Its code may have changed since."""
        name = _brand_words(brand.name)
        for old in past.brands.values():
            if old.code == brand.code and old.name == brand.name:
                if _present(old, country, past.runs):
                    return old
        same = [old for old in past.brands.values() if _brand_words(old.name) == name]
        same = [old for old in same if _present(old, country, past.runs)]
        return max(same, key=lambda b: _size(b, country, past.runs), default=None)

    async def _changes(
        self,
        catalog: _Catalog,
        runs: tuple[str, ...],
        brand: _Brand,
        asked: BrandChanges,
        notes: list[str],
    ) -> AdapterResult:
        sources = _sources(brand, asked.country, catalog.runs, unknown=True)
        newest = max((s.run for s in sources), default=catalog.runs[0])
        last = date.fromisoformat(newest[:10])
        since = asked.since or last - timedelta(days=90)
        if since >= last:
            raise InvalidOptions(f"The newest good crawl of this brand is {last}. Go further back")
        older = tuple(run for run in runs if run[:10] <= since.isoformat())[:_OLDER_RUNS]
        older = tuple(run for run in older if run[:10] >= _FIRST_FILES.isoformat())
        data: dict[str, JsonValue] = {**self._head(brand), "country": asked.country}
        past = await self._catalog(older, recent=False) if older else None
        old = self._then(past, brand, asked.country) if past else None
        first = (
            await self._rows(past, old, asked.country, doubts=False, whole=True)
            if past and old
            else None
        )
        if first is None or not first.rows:
            notes.append(
                f"No crawl around {since} lists this brand here, so there is nothing to compare. "
                "Try another date."
            )
            return self._result(catalog, data | {"total": 0}, notes, [], [], Page(total=0))
        now = await self._rows(catalog, brand, asked.country, whole=True)
        # Filter notes on the older crawl would repeat those on the newer one.
        before = self._filter(first.rows, asked, [])
        notes = [*notes, *now.notes, *(note for note in first.notes if "stops early" in note)]
        after = self._filter(now.rows, asked, notes)
        gone, new = await asyncio.to_thread(_changed, before, after)
        gone.sort(key=_where)
        new.sort(key=_where)
        large = max(len(before), len(after), 1)
        if abs(len(after) - len(before)) > 0.15 * large or len(gone) + len(new) > 0.4 * large:
            notes.append(
                "This is a large change. One of the two crawls was probably partial, or the store "
                "finder changed how it writes addresses. Check it before you use it."
            )
        notes.append(
            "Opened means the store finder lists it now and did not then. Closed means the "
            "reverse. A moved store shows up as both. Check one before you call it closed."
        )
        states = Counter({str(r["state"] or "not stated"): 0 for r in (*new, *gone)})
        opened, closed = Counter(states), Counter(states)
        opened.update(str(row["state"] or "not stated") for row in new)
        closed.update(str(row["state"] or "not stated") for row in gone)
        order = sorted(states, key=lambda s: (-opened[s] - closed[s], s))
        lists = {"opened": new, "closed": gone}
        if asked.change:
            lists = {asked.change: lists[asked.change]}
        shown = {name: rows[: asked.limit] for name, rows in lists.items()}
        if any(len(rows) > asked.limit for rows in lists.values()):
            notes.append(f"Each list shows the first {asked.limit}. Set state or raise limit.")
        if any(row["may_be_personal"] for rows in shown.values() for row in rows):
            notes.append(_PERSONAL_NOTE)
        return self._result(
            catalog,
            data
            | {
                "compared_crawls": {"before": first.crawls, "after": now.crawls},
                "locations_before": len(before),
                "locations_after": len(after),
                "opened_total": len(new),
                "closed_total": len(gone),
                "by_state": [{"state": s, "opened": opened[s], "closed": closed[s]} for s in order],
                **{name: cast("list[JsonValue]", rows) for name, rows in shown.items()},
                "total": sum(len(rows) for rows in lists.values()),
            },
            notes,
            [self._item(brand, row, name) for name, rows in shown.items() for row in rows],
            [*now.urls, *first.urls],
            Page(total=sum(len(rows) for rows in lists.values())),
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [StoreLocationsAdapter(settings, http)]
