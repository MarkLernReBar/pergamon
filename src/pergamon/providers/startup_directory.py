"""Startups in Y Combinator's public company directory, read from a daily community copy.

The yc-oss/api repository on GitHub copies the directory once a day. It is not run by Y Combinator
and states no license, so every row links to the company's own ycombinator.com page. Companies
write their own size, hiring flag and description.

A name and a topic arrive in the same ``query``. Names are tried first. A word that descriptions
only ever use as a name, such as Salesforce, never falls through to companies that mention it.
"""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from difflib import get_close_matches
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import BulkFile, Memory, read_file

_HOSTS = ("raw.githubusercontent.com",)
_BASE = "https://raw.githubusercontent.com/yc-oss/api/main"
_COMPANIES = "companies/all.json"
_META = "meta.json"
_MAX_FILE_BYTES = 45_000_000
_TTL_SECONDS = 21_600
_COLUMNS = tuple(
    "id name slug former_names small_logo_thumb_url website all_locations long_description "
    "one_liner team_size industry subindustry launched_at tags tags_highlighted top_company "
    "isHiring nonprofit batch status industries regions stage partners app_video_public "
    "demo_day_video_public app_answers question_answers url api".split()
)
_LICENSE = (
    "No license is stated by the yc-oss/api repository. The records come from Y Combinator's "
    "public company directory. Check Y Combinator's terms before you republish them."
)
_STATE_NAMES = {code: name.title().replace(" Of ", " of ") for name, code in US_STATES.items()}
_USA = "United States of America"
_COUNTRIES: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(("us", "usa", "united states", "america"), (_USA,)),
    **dict.fromkeys(("uk", "great britain", "britain"), ("United Kingdom",)),
    "uae": ("United Arab Emirates",),
    "korea": ("South Korea",),
    "czech republic": ("Czechia",),
    "north america": ("America / Canada", "Mexico"),
    "asia": ("Asia", "South Asia", "Southeast Asia", "East Asia"),
    "middle east": ("Middle East and North Africa",),
    "mena": ("Middle East and North Africa",),
    "latam": ("Latin America",),
}
_CITIES: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(("new york", "new york city", "nyc"), ("new york", "new york city")),
    "sf": ("san francisco",),
    "la": ("los angeles",),
    "washington dc": ("washington",),
    "bangalore": ("bengaluru",),
    "gurgaon": ("gurugram",),
    "tel aviv": ("tel aviv yafo",),
}
# Names of the provinces and states that office lines give as a code.
_AREAS = {
    "Australia": "nsw=new south wales,qld=queensland,vic=victoria,wa=western australia",
    "Brazil": "mg=minas gerais,pr=parana,rj=rio de janeiro,sp=sao paulo",
    "Canada": "ab=alberta,bc=british columbia,mb=manitoba,nb=new brunswick,nl=newfoundland and "
    "labrador,ns=nova scotia,on=ontario,qc=quebec,sk=saskatchewan",
    "Germany": "bb=brandenburg,bw=baden wurttemberg,by=bavaria,he=hesse,hh=hamburg,nrw=north rhine "
    "westphalia,sh=schleswig holstein",
    "India": "dl=delhi,gj=gujarat,hr=haryana,ka=karnataka,mh=maharashtra,tn=tamil nadu,up=uttar "
    "pradesh,wb=west bengal",
    "Mexico": "cdmx=ciudad de mexico,jal=jalisco,n l=nuevo leon,q r=quintana roo,yuc=yucatan",
    "Nigeria": "la=lagos state,yo=oyo",
    "Spain": "ct=catalonia,ga=galicia",
}
_AREA_NAMES = {
    (home, code): name
    for home, text in _AREAS.items()
    for code, name in (pair.split("=") for pair in text.split(","))
}
# Indian startups means startups in India.
_PEOPLE = dict(
    pair.split("=")
    for pair in (
        "african=africa,american=usa,argentinian=argentina,asian=asia,australian=australia,"
        "austrian=austria,bangladeshi=bangladesh,belgian=belgium,brazilian=brazil,british=britain,"
        "canadian=canada,chilean=chile,chinese=china,colombian=colombia,danish=denmark,"
        "dutch=netherlands,egyptian=egypt,emirati=uae,estonian=estonia,european=europe,"
        "filipino=philippines,finnish=finland,french=france,german=germany,ghanaian=ghana,"
        "greek=greece,indian=india,indonesian=indonesia,irish=ireland,israeli=israel,"
        "italian=italy,japanese=japan,kenyan=kenya,korean=korea,latin american=latin america,"
        "malaysian=malaysia,mexican=mexico,middle eastern=middle east,moroccan=morocco,"
        "nigerian=nigeria,north american=north america,norwegian=norway,pakistani=pakistan,"
        "peruvian=peru,polish=poland,portuguese=portugal,romanian=romania,russian=russia,"
        "saudi=saudi arabia,senegalese=senegal,singaporean=singapore,south african=south africa,"
        "south asian=south asia,southeast asian=southeast asia,spanish=spain,swedish=sweden,"
        "swiss=switzerland,taiwanese=taiwan,thai=thailand,turkish=turkey,ugandan=uganda,"
        "ukrainian=ukraine,vietnamese=vietnam"
    ).split(",")
)
# State codes that are also everyday words or capitals, such as AR for augmented reality.
_UNCLEAR_CODES = frozenset({"AR", "HI", "ID", "IN", "ME", "MS", "OK", "ON", "OR"})
_BEFORE_PLACES = frozenset({"in", "near", "around", "from"})
_LEGAL = frozenset(
    {"inc", "incorporated", "llc", "corp", "corporation", "ltd", "limited", "pbc", "gmbh"}
)
_ENDINGS = _LEGAL | {"co", "company"}
# Coinbase Global may be Coinbase, and Apollo Global is not Apollo. These only earn a hint.
_GROUP_WORDS = _ENDINGS | frozenset(
    "a ag bv global group holding holdings international labs plc pte pty s sas "
    "technologies".split()
)
_COMPANY_NOUNS = frozenset(
    {"startup", "startups", "company", "companies", "business", "businesses", "firm", "firms"}
)
_FILLERS = _COMPANY_NOUNS | frozenset(
    "a about all an and any are at backed based batch batches by called combinator currently did "
    "do does find for from funded get give has have i in is list located me near now of on or show "
    "still tell that the there to was were what which who with y yc".split()
)
# What people ask about one company. These are dropped only when a company name is left.
_ASKING = _FILLERS | frozenset(
    "acquired active around been big bought closed count dead description details employee "
    "employees former formerly go headcount headquartered headquarters hiring hq how inactive "
    "industry info information known large launched listed location locations many much name "
    "names nonprofit number offices operating overview people private profile public publicly "
    "remote size stage status tags team through top traded url website went when where".split()
)
_PLURAL_NOUNS = frozenset({"startups", "companies", "businesses", "firms"})
_SEASONS = {"w": "Winter", "x": "Spring", "s": "Summer", "f": "Fall"}
_BATCH = re.compile(
    r"\b(?:([wsfx])[ ']{0,2}(\d\d|20\d\d)|(winter|spring|summer|fall)[ ']{1,2}(\d\d|20\d\d))\b",
    re.IGNORECASE,
)
_BATCH_YEAR = re.compile(
    r"\b(?:yc|batch|class of) (20\d\d)\b|\b(20\d\d) (?:yc|batch)\b", re.IGNORECASE
)
_TEAM = r"(?:employees|people|staff)\b"
_SIZES = tuple(
    re.compile(pattern + r"(?:[ -]person)?\s*" + _TEAM, re.IGNORECASE)
    for pattern in (
        r"\b(?P<low>\d[\d,]*)\s*(?:to|-|\u2013|and)\s*(?P<high>\d[\d,]*)",
        r"\b(?:at least|no fewer than|no less than)\s+(?P<low>\d[\d,]*)",
        r"\b(?:up to|at most|no more than|not more than)\s+(?P<high>\d[\d,]*)",
        r"\b(?:over|more than|above)\s+(?P<over>\d[\d,]*)",
        r"\b(?:under|fewer than|less than|below)\s+(?P<under>\d[\d,]*)",
        r"\b(?P<low>\d[\d,]*)\+",
    )
) + (
    re.compile(r"\b(?P<same>\d[\d,]*)\s*(?:employees|staff)\b", re.IGNORECASE),
    re.compile(
        r"\b(?P<same>\d[\d,]*)[ -](?:person|people)(?= (?:startup|compan|business|firm|team))",
        re.IGNORECASE,
    ),
)
_ORDERS = {
    **dict.fromkeys(("largest", "biggest"), "largest"),
    "smallest": "smallest",
    **dict.fromkeys(("newest", "latest", "most recent"), "newest_batch"),
}
_ORDER = re.compile(rf"\b(?:top )?(?:\d+ )?({'|'.join(_ORDERS)})\b")
_REMOTE = re.compile(r"\b(?:(fully|100) remote|remote first|(?:partly|partially) remote)\b")
_NEGATED = re.compile(
    r"\b(?:not|isnt|arent|non|no longer|except|excluding)(?: (?:a|been|currently|yet))* "
    r"(hiring|active|inactive|acquired|public|remote)\b"
)
# Ordinary questions this directory cannot answer. Matching their words would mislead.
_NOT_COVERED = (
    (
        re.compile(r"\b(?:bay area|silicon valley)\b"),
        "The directory lists cities, not areas. Set city to San Francisco, Palo Alto or another "
        "city, or set state to California.",
    ),
    (
        re.compile(r"\b(?:series [a-f]|(?:pre )?seed (?:stage|round|funded)|raised|valuation)\b"),
        "The directory has no funding rounds or amounts. It only marks a stage as early or growth.",
    ),
    (
        re.compile(r"\b(?:founders?|ceos?|ctos?) (?:of|at|for)\b|\bwho founded\b"),
        "The directory copy does not name founders or staff. Open the company's yc_url page.",
    ),
    (
        re.compile(
            r"\b(?:not (?:based |located )?in|outside (?:of|the|us|usa|europe|california))\b"
        ),
        "No filter leaves out a place. Set city, state or country to a place you want.",
    ),
)
# One of these with a path after it is a page on someone else's site.
_SHARED_SITES = re.compile(
    r"(?:^|\.)(?:angel\.co|apple\.com|blogspot\.com|crunchbase\.com|facebook\.com|github\.com"
    r"|google\.com|instagram\.com|linkedin\.com|lnkd\.in|m\.me|medium\.com|notion\.site"
    r"|producthunt\.com|tally\.so|twitter\.com|webflow\.io|x\.com|ycombinator\.com|youtube\.com)$"
)
# Endings such as co.uk and com.br, which many sites share.
_SUFFIX = re.compile(r"(?:ac|agr|co|com|edu|gov|net|org)\.[a-z]{2}")
_HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?!js$)[a-z]{2,}")
_ALIAS_LEAD = re.compile(
    r"^(?:formerly(?: known as)?|former|f\.?k\.?a\.?|fmr\.?|aka|was|prev|prior:|d\.?b\.?a\.?|by"
    r"|makers of)\s+",
    re.IGNORECASE,
)
_BASE_NOTE = (
    "This is a daily community copy of Y Combinator's public directory, not a Y Combinator "
    "service. Companies report their own team size and hiring flag, with no date. The directory "
    "does not show revenue, money raised or founders. locations lists every office named, not a "
    "headquarters. launched_at is when the directory page launched, not when the company started. "
    "yc_partner is the first name of a Y Combinator partner. A description may hold a person's "
    "name or email."
)
_STATUS_NOTE = (
    "Acquired means another company bought it. Inactive means Y Combinator no longer lists it as "
    "operating."
)
_OTHER_NAME_NOTE = (
    "A row marked other_name had that name before or uses it beside its name or as its web address."
)

Status = Literal["active", "public", "acquired", "inactive"]
Rows = list["_Company"]
_MATCHED_ON = {
    0: "name",
    1: "other_name",
    2: "part_of_name",
    3: "part_of_name",
    4: "part_of_other_name",
    5: "tag_or_industry",
    6: "one_liner",
    7: "description",
    8: "website",
    9: "part_of_other_name",
}
_NO_TIER = 10


class CompanySearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description=(
            "A company name, a former name, a website or what the company does, such as Stripe, "
            "openphone.com or payroll. A place, batch, size or hiring in the words is read as a "
            "filter, such as fintech companies hiring in Texas."
        ),
    )
    match: Literal["auto", "name", "description"] = Field(
        default="auto",
        description=(
            "auto tries company names first, then what companies do. name looks only at names and "
            "websites. description finds companies whose profile mentions the words, such as "
            "those that work with Salesforce."
        ),
    )
    industry: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description=(
            "Industry or sub-industry, such as Fintech, Healthcare, B2B, Security, Construction "
            "or Supply Chain and Logistics."
        ),
    )
    tags: list[str] = Field(
        default_factory=list,
        max_length=10,
        description="Topic tags a company must all have, such as AI, SaaS or Developer Tools.",
    )
    batch: str | None = Field(
        default=None,
        max_length=20,
        description="Y Combinator batch, such as Winter 2024, W24 or 2024 for the whole year.",
    )
    status: Status | None = Field(
        default=None,
        description=(
            "active means operating, public means on a stock market, acquired means bought and "
            "inactive means closed. Leave out for all of them with a count of each."
        ),
    )
    stage: Literal["early", "growth"] | None = Field(
        default=None, description="Company stage in the directory."
    )
    min_team_size: int | None = Field(
        default=None, ge=1, le=1_000_000, description="Smallest number of employees."
    )
    max_team_size: int | None = Field(
        default=None, ge=1, le=1_000_000, description="Largest number of employees."
    )
    hiring: bool | None = Field(
        default=None, description="true for companies marked as hiring, false for the others."
    )
    top_company: bool | None = Field(
        default=None, description="true for companies on Y Combinator's top companies list."
    )
    nonprofit: bool | None = Field(default=None, description="true for nonprofits only.")
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description=(
            "City of any office, such as Austin, NYC, Portland, OR or Toronto, Ontario, Canada."
        ),
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="US state of any office, as a name or two letters, such as Texas or TX.",
    )
    country: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "Country, world region or province outside the USA, such as Canada, Europe or Ontario."
        ),
    )
    remote: Literal["fully", "partly"] | None = Field(
        default=None, description="Remote work policy in the directory."
    )
    sort: Literal["best_match", "largest", "smallest", "newest_batch", "name"] = Field(
        default="best_match",
        description=(
            "best_match puts names first, then operating companies, top companies and larger teams."
        ),
    )
    limit: int = Field(default=10, ge=1, le=100, description="How many companies to return.")
    offset: int = Field(
        default=0, ge=0, le=100_000, description="How many matching companies to skip."
    )

    @field_validator("tags")
    @classmethod
    def _short_tags(cls, value: list[str]) -> list[str]:
        if any(not 1 <= len(tag.strip()) <= 80 for tag in value):
            raise ValueError("Each tag needs 1 to 80 characters")
        return value

    @field_validator("batch")
    @classmethod
    def _known_batch(cls, value: str | None) -> str | None:
        if value and not re.fullmatch(r"20\d\d", value) and not _BATCH.fullmatch(value):
            raise ValueError("Write a batch as Winter 2024, W24 or 2024. X24 means Spring 2024")
        return value

    @field_validator("state")
    @classmethod
    def _known_state(cls, value: str | None) -> str | None:
        code = _state(value) if value else None
        if value and not code:
            raise ValueError("Use a US state such as Texas or TX. Use city or country elsewhere")
        return code

    @model_validator(mode="after")
    def _ordered(self) -> CompanySearch:
        if self.min_team_size and self.max_team_size and self.min_team_size > self.max_team_size:
            raise ValueError("min_team_size is larger than max_team_size")
        return self


class CompanyGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    slug: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description=(
            "The last part of the company's ycombinator.com page address, such as airbnb. The "
            "whole address works too."
        ),
    )
    domain: str | None = Field(
        default=None,
        min_length=3,
        max_length=300,
        description="The company's website, such as stripe.com.",
    )

    @field_validator("slug")
    @classmethod
    def _plain_slug(cls, value: str | None) -> str | None:
        slug = _page_slug(value) or value.casefold() if value else None
        if slug and not re.fullmatch(r"[a-z0-9_-]+", slug):
            raise ValueError("Use the page name, such as airbnb. Use companies.search for a name")
        return slug

    @field_validator("domain")
    @classmethod
    def _real_domain(cls, value: str | None) -> str | None:
        if value and not _host(value):
            raise ValueError("Use a website such as stripe.com")
        return value

    @model_validator(mode="after")
    def _one(self) -> CompanyGet:
        if bool(self.slug) == bool(self.domain):
            raise ValueError("Give either slug or domain")
        return self


@dataclass(frozen=True, slots=True)
class _Company:
    facts: dict[str, JsonValue]
    names: tuple[tuple[str, ...], ...]
    others: tuple[tuple[str, ...], ...]
    labels: frozenset[str]
    short: frozenset[str]
    words: frozenset[str]
    places: tuple[tuple[str, frozenset[str], str], ...]
    batch_order: tuple[int, int]

    @property
    def live(self) -> bool:
        return self.facts["status"] in ("Active", "Public")

    @property
    def size(self) -> int:
        return cast("int | None", self.facts["team_size"]) or 0

    def spells(self, words: tuple[str, ...]) -> bool:
        """Whether a current or former name is written with exactly these words."""
        former = cast("list[str]", self.facts["former_names"])
        return any(_tokens(name) == words for name in (str(self.facts["name"]), *former))

    def name_tier(self, words: tuple[str, ...]) -> int | None:
        joined = "".join(words)
        if not joined:
            return None
        if any("".join(name) == joined for name in self.names):
            return 0
        if any("".join(name) == joined for name in self.others):
            return 1
        main = self.names[0]
        if main[: len(words)] == words:
            return 2
        if set(words) <= set(main):
            return 3
        return 4 if any(set(words) <= set(name) for name in self.others) else None

    def text_tier(self, stems: tuple[str, ...]) -> int | None:
        for tier, words in ((5, self.labels), (6, self.short), (7, self.words)):
            if _covers(stems, words):
                return tier
        return None


@dataclass(frozen=True, slots=True)
class _Catalog:
    companies: tuple[_Company, ...]
    as_of: str
    regions: dict[str, str]
    home_countries: frozenset[str]
    cities: Counter[str]
    areas: Counter[str]
    offices: dict[str, dict[str, str]]
    batches: frozenset[str]
    exact: frozenset[str]
    topics: frozenset[str]
    industries: tuple[str, ...]
    tags: tuple[str, ...]


@dataclass(slots=True)
class _Answer:
    """What a query matched, the tier of each company and what was read out of the words."""

    tiers: dict[int, int]
    read: dict[str, Any]
    notes: list[str]
    topic: bool = False
    name: str = ""
    first: frozenset[int] = frozenset()


def _fold(value: str) -> str:
    plain = unicodedata.normalize("NFKD", value.casefold())
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return re.sub(r"['\u2019`]", "", plain).replace("&", " and ")


def _tokens(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", _fold(value)))


def _key(value: str) -> str:
    return " ".join(_tokens(value))


def _name_words(value: str) -> tuple[str, ...]:
    """The words of a company name without The, Inc and the like."""
    words = list(_tokens(value))
    while len(words) > 1 and words[-1] in _ENDINGS:
        words.pop()
    if len(words) > 1 and words[0] == "the":
        words.pop(0)
    return tuple(words)


def _stem(word: str) -> str:
    if word in ("news", "sales") or len(word) < 4 or word.endswith(("ss", "us", "is")):
        return word
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    return word.removesuffix("s")


def _stems(value: str) -> tuple[str, ...]:
    return tuple(_stem(word) for word in _tokens(value))


def _index(values: Iterable[str]) -> frozenset[str]:
    """Words plus neighbours joined, so health tech and healthtech meet."""
    found: set[str] = set()
    for value in values:
        stems = _stems(value)
        found.update(stems)
        found.update(a + b for a, b in zip(_tokens(value), stems[1:], strict=False))
    return frozenset(found)


def _covers(stems: Sequence[str], words: frozenset[str]) -> bool:
    if not stems:
        return False
    for i, stem in enumerate(stems):
        before = i > 0 and stems[i - 1] + stem in words
        after = i + 1 < len(stems) and stem + stems[i + 1] in words
        if stem not in words and not before and not after:
            return False
    return True


def _host(address: str) -> str | None:
    """The site in a pasted address or email, or None for anything else."""
    if re.search(r"\s", address):
        return None
    try:
        host = urlsplit(address if "//" in address else f"//{address}").hostname or ""
    except ValueError:
        return None
    host = host.removeprefix("www.").rstrip(".")
    return host if _HOST.fullmatch(host) else None


def _page_slug(address: str) -> str | None:
    if _host(address) != "ycombinator.com":
        return None
    found = re.search(r"/companies/([\w-]+)/?(?:[?#].*)?$", address)
    return found[1].casefold() if found else None


def _state(value: str) -> str | None:
    code = US_STATES.get(_key(value), value.upper())
    return code if code in STATE_CODES else None


def _country(value: str, regions: dict[str, str]) -> tuple[str, ...]:
    key = _key(value).removeprefix("the ")
    return _COUNTRIES.get(key) or ((regions[key],) if key in regions else ())


def _batches(value: str) -> list[str]:
    found = _BATCH.fullmatch(value)
    if not found:
        return [f"{season} {value}" for season in _SEASONS.values()]
    season = _SEASONS[found[1].casefold()] if found[1] else found[3].title()
    return [f"{season} 20{(found[2] or found[4])[-2:]}"]


def _aliases(name: str) -> list[str]:
    """Quo (fka OpenPhone) also answers to OpenPhone."""
    found = [_ALIAS_LEAD.sub("", part) for part in re.findall(r"\(([^()]*)\)?", name)]
    main = name.split("(")[0]
    if not name.startswith("/"):
        halves = [part.strip() for part in re.split(r"[/|]", main)]
        found += [half for half in halves if len(half) > 2 and half != main.strip()]
    return [part for part in found if part.casefold() != "acquired"]


def _text(value: object) -> str | None:
    text = value.strip() if isinstance(value, str) else ""
    return text if text and text != "Unspecified" else None


def _list(value: object) -> list[str]:
    return [t for v in value if (t := _text(v))] if isinstance(value, list) else []


def _flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _moment(value: object) -> str | None:
    try:
        return datetime.fromtimestamp(value, UTC).isoformat() if isinstance(value, int) else None
    except (OSError, OverflowError, ValueError):
        return None


def _company(row: dict[str, Any]) -> _Company:
    name, slug, number = _text(row.get("name")), _text(row.get("slug")), row.get("id")
    if not name or not slug or not isinstance(number, int):
        raise UpstreamError("The startup directory has a row with no name, slug or id")
    website = _text(row.get("website"))
    website = None if website in ("http://", "https://") else website
    host = _host(website or "")
    if host and _SHARED_SITES.search(host):
        address = str(website)
        page = urlsplit(address if "//" in address else f"//{address}").path.strip("/")
        host = None if page else host
    size = row.get("team_size")
    batch = _text(row.get("batch"))
    logo = _text(row.get("small_logo_thumb_url"))
    locations = [part.strip() for part in str(row.get("all_locations") or "").split(";")]
    locations = [part for part in locations if part]
    facts: dict[str, JsonValue] = {
        "name": name,
        "slug": slug,
        "yc_id": number,
        "former_names": [*_list(row.get("former_names"))],
        "status": _text(row.get("status")),
        "batch": batch,
        "stage": _text(row.get("stage")),
        "team_size": size if isinstance(size, int) and size >= 0 else None,
        "is_hiring": _flag(row.get("isHiring")),
        "top_company": _flag(row.get("top_company")),
        "nonprofit": _flag(row.get("nonprofit")),
        "website": website,
        "domain": host,
        "one_liner": _text(row.get("one_liner")),
        "description": _text(row.get("long_description")),
        "industry": _text(row.get("industry")),
        "subindustry": _text(row.get("subindustry")),
        "industries": [*_list(row.get("industries"))],
        "tags": [*_list(row.get("tags"))],
        "highlighted_tags": [*_list(row.get("tags_highlighted"))],
        "locations": [*locations],
        "regions": [*_list(row.get("regions"))],
        "launched_at": _moment(row.get("launched_at")),
        "yc_partner": _text(row.get("partners")),
        "logo_url": logo if logo and logo.startswith("https://") else None,
        "app_video_public": _flag(row.get("app_video_public")),
        "demo_day_video_public": _flag(row.get("demo_day_video_public")),
        "app_answers": _flag(row.get("app_answers")),
        "question_answers": _flag(row.get("question_answers")),
        "yc_url": _text(row.get("url")),
        "json_url": _text(row.get("api")),
    }
    if isinstance(size, int) and size < 0:
        facts["team_size_label"] = f"The directory shows {size}, which is not a size."
    former = cast("list[str]", facts["former_names"])
    others = {
        _name_words(alias)
        for each in (name, *former)
        for alias in (*_aliases(each), each, each.split("(")[0])
    }
    names = (_name_words(name.split("(")[0]) or _name_words(name), _name_words(name))
    # Boom Supersonic is listed as Boom, and its site is boomsupersonic.com.
    site = [part for part in (host or "").split(".")[:-1] if part not in ("com", "co", "org")]
    if len(site) == 1:
        others.add(_tokens(site[0]))
    places = []
    for location in locations:
        parts = location.split(", ")
        home = _USA if parts[-1] in ("USA", "United States") else parts[-1]
        area = _key(parts[-2]) if len(parts) > 1 else ""
        full = _STATE_NAMES.get(area.upper()) if home == _USA else _AREA_NAMES.get((home, area))
        places.append((_key(parts[0]), frozenset({area, _key(full or area)} - {""}), home))
    labels = _index([*cast("list[str]", facts["industries"]), *cast("list[str]", facts["tags"])])
    short = labels | _index([str(facts["one_liner"] or ""), name])
    season, _, year = (batch or "").partition(" ")
    seasons = list(_SEASONS.values())
    return _Company(
        facts=facts,
        names=names,
        others=tuple(o for o in others - {names[0]} if o and not set(o) <= _ENDINGS),
        labels=labels,
        short=short,
        words=short | _index([str(facts["description"] or "")]),
        places=tuple(places),
        batch_order=(int(year), seasons.index(season)) if season in seasons else (0, 0),
    )


def _json(file: BulkFile, name: str) -> Any:
    try:
        return json.loads(file.content)
    except ValueError as exc:
        raise UpstreamError(f"The startup directory file {name} is cut off or not JSON") from exc


def _parse(companies: BulkFile, meta: BulkFile) -> _Catalog:
    about = _json(meta, _META)
    try:
        as_of = datetime.fromisoformat(about["last_updated"]).isoformat()
        promised = about["companies"]["all"]["count"]
    except (KeyError, TypeError, ValueError) as exc:
        raise UpstreamError(f"{_META} has no last_updated or companies.all.count") from exc
    rows = _json(companies, _COMPANIES)
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        raise UpstreamError(f"The startup directory file {_COMPANIES} is not a list of companies")
    seen = set().union(*rows)
    if missing := [column for column in _COLUMNS if column not in seen]:
        raise UpstreamError(f"{_COMPANIES} no longer has these columns: {', '.join(missing)}")
    if promised != len(rows):
        raise UpstreamError(
            f"{_META} promises {promised} companies and {_COMPANIES} has {len(rows)}. Try again."
        )
    found = tuple(_company(row) for row in rows)
    if len({c.facts["yc_id"] for c in found}) < len(found):
        raise UpstreamError(f"{_COMPANIES} lists a company twice. Try again later.")
    for field in ("status", "batch", "team_size", "is_hiring"):
        if 2 * sum(c.facts[field] is None for c in found) > len(found):
            raise UpstreamError(f"{_COMPANIES} has no usable {field} for most companies")

    lists = ("former_names", "industries", "tags", "regions")
    texts = ("website", "one_liner", "long_description", "stage", "all_locations")
    for column in (*lists, *texts):
        kind = list if column in lists else str
        if not any(isinstance(row.get(column), kind) for row in rows):
            raise UpstreamError(f"{_COMPANIES} has no usable {column} for any company")

    def labels(*fields: str) -> tuple[str, ...]:
        lists = (cast("list[str]", c.facts[field]) for c in found for field in fields)
        return tuple(label for label, _ in Counter(x for y in lists for x in y).most_common())

    remote = ("Remote", "Fully Remote", "Partly Remote")
    return _Catalog(
        companies=found,
        as_of=as_of,
        regions={_key(r): r for r in labels("regions") if r not in remote},
        home_countries=frozenset(home for c in found for _, _, home in c.places),
        cities=Counter(city for c in found for city in {p[0] for p in c.places} if len(city) > 3),
        areas=Counter(
            area
            for c in found
            for area in {a for _, areas, home in c.places if home != _USA for a in areas}
            if len(area) > 3
        ),
        offices=_offices(found),
        batches=frozenset(str(c.facts["batch"]) for c in found),
        exact=frozenset("".join(name) for c in found for name in (*c.names, *c.others)),
        topics=frozenset("".join(_stems(x)) for x in labels("tags", "industries")),
        industries=labels("industries"),
        tags=labels("tags"),
    )


def _offices(companies: Iterable[_Company]) -> dict[str, dict[str, str]]:
    """Every way to write a listed office as city, area and country, with its filters."""
    found: dict[str, dict[str, str]] = {}
    for city, areas, home in dict.fromkeys(place for c in companies for place in c.places):
        homes = {_key(home), *(short for short, full in _COUNTRIES.items() if full == (home,))}
        for area in areas:
            code = US_STATES.get(area, area.upper())
            read = {"city": f"{city}, {area}, {_key(home)}"}
            if home == _USA:
                read = {"city": city, "state": code}
            for name in (city, *(short for short, full in _CITIES.items() if city in full)):
                found |= dict.fromkeys(
                    (f"{name} {area}", *(f"{name} {area} {h}" for h in homes)), read
                )
        if home != _USA:
            found |= {f"{city} {h}": {"city": f"{city}, {_key(home)}"} for h in homes}
    return found


def _pick_labels(wanted: str, labels: Sequence[str], *, starts: bool = False) -> list[str]:
    """The label itself in any spelling, or every label that contains the words.

    With ``starts``, health also picks Healthcare.
    """
    joined = "".join(_stems(wanted))
    same = [label for label in labels if "".join(_stems(label)) == joined]
    starts = starts and len(joined) > 4
    return same or [
        label
        for label in labels
        if _covers(_stems(wanted), words := _index([label]))
        or (starts and any(word.startswith(joined) for word in words))
    ]


def _near(wanted: str, labels: Iterable[str]) -> str:
    by_key = {_key(label): label for label in labels}
    close = [by_key[k] for k in get_close_matches(_key(wanted), by_key, 4, 0.6)]
    return f" Close ones are {', '.join(close)}." if close else ""


def _read_place(
    words: list[tuple[str, bool]], catalog: _Catalog
) -> tuple[list[tuple[str, bool]], dict[str, str], bool]:
    """Take places off a query. The last value is False when a place was only a guess."""
    found: dict[str, str] = {}
    certain = False

    def kind(start: int, end: int, sure: bool) -> dict[str, str]:
        span = words[start:end]
        text = " ".join(_key(word) for word, _ in span)
        code = span[0][0] if len(span) == 1 else ""
        if not found and text in catalog.offices:
            # Portland or Seattle is not Portland, OR.
            loose = (w for w, comma in span[1:] if w.islower() and not comma)
            if not any(word.upper() in _UNCLEAR_CODES for word in loose):
                return catalog.offices[text]
        if "state" not in found:
            if text in US_STATES:
                return {"state": US_STATES[text]}
            clear = code.isupper() and code not in _UNCLEAR_CODES
            if text != "la" and code.upper() in STATE_CODES and (sure or clear):
                return {"state": code.upper()}
        if "city" not in found and text in _CITIES:
            return {"city": text}
        if "country" not in found:
            if end < len(words):
                text = _PEOPLE.get(text, text)
            if _country(text, catalog.regions):
                shout = len(text) > 2 or code.isupper() or sure
                return {"country": text} if shout else {}
            # Ontario is a province of 125 companies and a small city in California.
            if "state" not in found and catalog.areas[text] > catalog.cities[text]:
                return {"country": text}
        known = catalog.cities[text] >= (1 if sure or len(span) > 1 else 10) and text != "remote"
        return {"city": text} if "city" not in found and known else {}

    for _ in range(3):
        spans = [(i, len(words)) for i in range(max(0, len(words) - 10), len(words))]
        spans += [(0, j) for j in range(min(6, len(words)), 0, -1)]
        spans += [
            (i, j)
            for i in range(1, len(words))
            if words[i - 1][0].casefold() in _BEFORE_PLACES
            for j in range(min(i + 10, len(words)), i, -1)
        ]
        spans += [
            (i, j)
            for i in range(len(words))
            for j in (i + 2, i + 1)
            if j < len(words) and " ".join(_key(word) for word, _ in words[i:j]) in _PEOPLE
        ]
        for start, end in spans:
            led = start > 0 and words[start - 1][0].casefold() in _BEFORE_PLACES
            sure = led or words[start][1]
            beside = bool(found) and end == len(words)  # Boise in Boise ID
            if place := kind(start, end, sure or beside):
                found |= place
                certain = certain or sure or len(place) > 1 or "," in place.get("city", "")
                words = words[: start - led] + words[end:]
                break
        else:
            break
    return words, found, certain


def _subject(words: Sequence[str], catalog: _Catalog) -> tuple[str, ...]:
    """The company a question is about. What batch was Stripe in is about Stripe."""
    if _PLURAL_NOUNS & set(words):
        return ()
    spans = [(i, j) for i in range(len(words)) for j in range(i + 1, len(words) + 1)]
    for start, end in sorted(spans, key=lambda span: span[0] - span[1]):
        name = _name_words(" ".join(words[start:end]))
        before = words[start - 1] if start else "is"
        if (
            "".join(name) in catalog.exact
            and "".join(map(_stem, name)) not in catalog.topics
            and before in _FILLERS - _BEFORE_PLACES
            and _ASKING.issuperset((*words[:start], *words[end:]))
            and not _ASKING.issuperset(name)
        ):
            return tuple(words[start:end])
    return ()


def _read_facts(
    words: list[str], topics: frozenset[str]
) -> tuple[list[str], dict[str, Any], list[str]]:
    """Hiring, status, top and largest at the edge of a phrase about companies are filters."""
    facts: dict[str, dict[str, Any]] = {
        "hiring": {"hiring": True},
        "acquired": {"status": "acquired"},
        "inactive": {"status": "inactive"},
        "active": {"status": "active"},
        "remote": {"remote": "fully"},
        "top": {"top_company": True},
    }
    read: dict[str, Any] = {}
    notes: list[str] = []
    about = any(w in _COMPANY_NOUNS for w in words)
    text = " ".join(words)
    while found := _NEGATED.search(text):
        text = f"{text[: found.start()]} {text[found.end() :]}"
        if found[1] == "hiring":
            read["hiring"] = False
        elif found[1] == "active":
            read["status"] = "inactive"
        else:
            instead = "remote to partly" if found[1] == "remote" else "status to the one you want"
            notes.append(
                f"The words {found[0]} were not used. No filter leaves out {found[1]} companies. "
                f"Set {instead}."
            )
    if found := _REMOTE.search(text):
        text = f"{text[: found.start()]} {text[found.end() :]}"
        read["remote"] = "partly" if found[0].startswith("part") else "fully"
    if found := _ORDER.search(text):
        rest = f"{text[: found.start()]} {text[found.end() :]}"
        topic = "".join(_stem(w) for w in rest.split() if w not in _FILLERS) in topics
        listed = about or topic or not {"yc", "batch", "batches"}.isdisjoint(words)
        if listed and _FILLERS.issuperset(text[: found.start()].split()):
            text, read["sort"] = rest, _ORDERS[found[1]]
    words = text.split()
    plain = [w for w in words if w not in _FILLERS]
    for word in (plain[:1] if about else []) + ([] if plain[-1:] == ["top"] else plain[-1:]):
        if word in facts and (about or len(plain) > 1):
            read |= facts[word]
            words = [w for w in words if w != word]
    return words, read, notes


def _asks_for_role(words: list[str]) -> bool:
    """Startups hiring engineers asks for a job. Hiring software is a product."""
    if "hiring" not in words:
        return False
    at = words.index("hiring")
    return bool(_COMPANY_NOUNS & set(words[:at])) and bool(set(words[at + 1 :]) - _FILLERS)


def _used_as_name(words: Sequence[str], companies: Iterable[_Company], gap: str) -> bool:
    """Whether profiles write these words as a name, such as Salesforce, not as a topic."""
    phrase = re.compile(r"\b" + gap.join(map(re.escape, words)) + r"\b", re.IGNORECASE)
    uses: list[str] = []
    for company in companies:
        for field in ("one_liner", "description"):
            uses += phrase.findall(str(company.facts[field] or ""))
    capital = [u for u in uses if all(part[0].isupper() for part in re.findall(r"\w+", u))]
    acronym = all(u.isupper() for u in uses)
    return bool(uses) and not acronym and len(capital) > 0.8 * len(uses)


def _side_by_side(words: Sequence[str], company: _Company) -> bool:
    """Whether the profile has the words next to each other, as in Scale AI."""
    phrase = r"\b" + r"(?:[\s&/-]{1,3}|\.)".join(map(re.escape, words)) + r"s?\b"
    fields = ("name", "one_liner", "description")
    return any(re.search(phrase, _fold(str(company.facts[f] or ""))) for f in fields)


def _label(company: _Company) -> str:
    site = company.facts["domain"] or company.facts["yc_url"]
    return f"{company.facts['name']} ({site})"


class StartupDirectoryAdapter(SourceAdapter):
    provider_id = "yc-companies"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory(_TTL_SECONDS)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Y Combinator company directory",
            description=(
                "Startups funded by Y Combinator, with website, team size, batch, status, "
                "industry, offices and hiring flag. Updated daily."
            ),
            homepage="https://github.com/yc-oss/api",
            license=_LICENSE,
            attribution="Y Combinator company directory, copied by yc-oss/api on GitHub",
            capabilities=(
                CapabilityDescriptor(
                    id="companies.search",
                    summary=(
                        "Find Y Combinator startups by name, website, industry, batch, team size, "
                        "office location, status or whether they are hiring."
                    ),
                    input_model=CompanySearch,
                ),
                CapabilityDescriptor(
                    id="companies.get",
                    summary=(
                        "Look up one Y Combinator startup by its website or directory page name to "
                        "see its team size, batch, status, industry and offices."
                    ),
                    input_model=CompanyGet,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"companies.search", "companies.get"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        catalog = await self._memory.remember("catalog", self._load)
        if isinstance(options, CompanySearch):
            return self._search(catalog, options)
        return self._get(catalog, cast(CompanyGet, options))

    async def _load(self) -> _Catalog:
        async def read(name: str) -> BulkFile:
            return await read_file(
                self._http,
                self._settings,
                provider="The startup directory",
                url=f"{_BASE}/{name}",
                allowed_hosts=_HOSTS,
                max_bytes=_MAX_FILE_BYTES,
            )

        companies, meta = await asyncio.gather(read(_COMPANIES), read(_META))
        return await asyncio.to_thread(_parse, companies, meta)

    def _get(self, catalog: _Catalog, options: CompanyGet) -> AdapterResult:
        if options.slug:
            found = [c for c in catalog.companies if c.facts["slug"] == options.slug]
            notes = [] if found else [f"No directory page is named {options.slug}."]
            hint = options.slug
        else:
            answer = self._by_site(catalog, str(options.domain))
            found = [catalog.companies[i] for i in answer.tiers]
            notes, hint = answer.notes, ""
        if not found and hint:
            notes += self._same_name(catalog, hint)
        return self._result(catalog, found, len(found), notes, None, {})

    @staticmethod
    def _same_name(catalog: _Catalog, name: str) -> list[str]:
        words = _name_words(name)
        ranked = [(tier, c) for c in catalog.companies if (tier := c.name_tier(words)) in (0, 1)]
        alike = [c for _, c in sorted(ranked, key=lambda pair: pair[0])]
        if not alike:
            return ["The company may not be a Y Combinator company, or may use another site."]
        listed = ", ".join(_label(c) for c in alike[:3])
        return [f"Similar names in the directory: {listed}. Check that it is the same company."]

    def _by_site(self, catalog: _Catalog, address: str) -> _Answer:
        slug, host = _page_slug(address), _host(address) or ""
        own = not _SUFFIX.fullmatch(host) and not _SHARED_SITES.search(host)
        tiers: dict[int, int] = {}
        for i, company in enumerate(catalog.companies):
            site = str(company.facts["domain"] or "")
            if slug:
                same = company.facts["slug"] == slug
            else:
                same = bool(site) and (
                    f".{host}".endswith(f".{site}") or (own and site.endswith(f".{host}"))
                )
            if same:
                tiers[i] = 8
        if tiers:
            return _Answer(tiers, {}, [])
        if not slug and _SHARED_SITES.search(host):
            note = f"{host} is shared by many companies. Use the company's own website or name."
            return _Answer({}, {}, [note])
        main = slug or max(host.split(".")[:-1], key=len)
        note = f"No company in the directory lists {slug or host} as its page or website."
        return _Answer({}, {}, [note, *self._same_name(catalog, main)])

    def _ask(self, catalog: _Catalog, options: CompanySearch) -> _Answer:
        query = options.query or ""
        companies = catalog.companies

        def named(words: tuple[str, ...]) -> dict[int, int]:
            if options.match == "description":
                return {}
            tiers = ((i, c.name_tier(words)) for i, c in enumerate(companies))
            return {i: tier for i, tier in tiers if tier is not None}

        def about(words: Sequence[str]) -> dict[int, int]:
            stems = tuple(_stem(w) for w in words)
            tiers = ((i, c.text_tier(stems)) for i, c in enumerate(companies))
            return {i: tier for i, tier in tiers if tier is not None}

        def exact(tiers: dict[int, int]) -> bool:
            return min(tiers.values(), default=9) < 2

        def only_names(
            tiers: dict[int, int],
            words: Sequence[str],
            read: dict[str, Any],
            typed: Sequence[str] = (),
        ) -> _Answer:
            shown = " ".join(words)
            notes = [] if 0 in tiers.values() else [f"No company is listed as exactly {shown}."]
            if notes and not exact(tiers):
                notes += like(words)
            others = about(words).keys() - tiers.keys()
            if more := sum(_side_by_side(words, companies[i]) for i in others):
                notes.append(
                    f"Other profiles that mention {shown}: {more}. Set match to description to "
                    "list them."
                )
            return _Answer(tiers, read, notes, name="".join(typed or words))

        def like(words: Sequence[str]) -> list[str]:
            """Cruise Automation may be Cruise. That earns a hint and not a row."""
            for end in range(len(words) - 1 if len(words) < 4 else 0, 0, -1):
                head = words[:end]
                if "".join(head) in catalog.exact and "".join(map(_stem, head)) not in topics:
                    return self._same_name(catalog, " ".join(head))
            return []

        full, typed = _name_words(query), _tokens(query)
        if not full:
            return _Answer({}, {}, ["The query has no letters or numbers to look for."])
        if _host(query) and options.match != "description":
            answer = self._by_site(catalog, query)
            # Vendr.co is a listed name. Mono is not the name mono.co.
            same = {i: t for i, t in named(full).items() if t < 2 and companies[i].spells(typed)}
            return answer if answer.tiers or not same else _Answer(same, {}, [])
        tiers = named(full)
        owner = _name_words(re.sub(r"['\u2019]s\b", "", query))
        if not exact(tiers) and exact(named(owner)):  # DoorDash's
            full, tiers = owner, named(owner)
        labels, topics = (*catalog.tags, *catalog.industries), catalog.topics
        if exact(tiers) and (options.match == "name" or "".join(map(_stem, full)) not in topics):
            return only_names(tiers, full, {}, typed)

        core = list(full)
        while len(core) > 1 and core[-1] in _GROUP_WORDS:
            core.pop()
        if len(core) < len(full) and not tiers and "".join(map(_stem, core)) not in topics:
            if exact(named(tuple(core))):
                note = f"No company is listed as exactly {' '.join(full)}."
                return _Answer({}, {}, [note, *self._same_name(catalog, " ".join(core))])

        read: dict[str, Any] = {}
        text = re.sub(r"['\u2019]s\b", "", query)
        if options.match != "description" and (company := _subject(_tokens(text), catalog)):
            return only_names(named(_name_words(" ".join(company))), company, {})
        if (batch := _BATCH.search(text)) and (
            batch[3] or _batches(batch[0])[0] in catalog.batches  # x86 is not Spring 2086
        ):
            read["batch"] = _batches(batch[0])[0]
            text = f"{text[: batch.start()]} {text[batch.end() :]}"
        elif year := _BATCH_YEAR.search(text):
            read["batch"] = year[1] or year[2]
            text = f"{text[: year.start()]} {text[year.end() :]}"
        for pattern in _SIZES:
            if size := pattern.search(text):
                for name, number in size.groupdict().items():
                    step = {"over": 1, "under": -1}.get(name, 0)
                    if name not in ("high", "under"):
                        read["min_team_size"] = int(number.replace(",", "")) + step
                    if name not in ("low", "over"):
                        read["max_team_size"] = int(number.replace(",", "")) + step
                text = f"{text[: size.start()]} {text[size.end() :]}"
                break
        for pattern, note in _NOT_COVERED:
            if options.match == "auto" and pattern.search(_key(text)):
                return _Answer({}, read, [note])
        pieces = [
            (m[0], text[: m.start()].rstrip().endswith(","))
            for m in re.finditer(r"[^\W_]+(?:[.'\u2019&-][^\W_]+)*", text)
        ]

        def split(
            pieces: list[tuple[str, bool]],
        ) -> tuple[list[str], list[str], dict[str, Any], list[str]]:
            whole = [t for word, _ in pieces for t in _tokens(word)]
            words, facts, notes = _read_facts(whole, topics)
            return words, [w for w in words if w not in _FILLERS], facts, notes

        def seen_as_name(words: Sequence[str], rows: Iterable[int], gap: str) -> bool:
            return _used_as_name(words, [companies[i] for i in rows], gap)

        rest, places, certain = _read_place(pieces, catalog)
        words, plain, facts, notes = split(rest)
        if places and not certain and plain:
            # Texas Instruments is not a Texas company that mentions instruments.
            whole = [t for word, _ in pieces for t in _tokens(word)]
            topic = 5 in about(plain).values() and not seen_as_name(whole, about(whole), r"\W+")
            if not topic and not exact(named(_name_words(" ".join(plain)))):
                rest, places = pieces, {}
                words, plain, facts, notes = split(pieces)
        company = _subject([t for word, _ in rest for t in _tokens(word)], catalog)
        if company and options.match != "description":
            return only_names(named(_name_words(" ".join(company))), company, read | places)
        read |= places | facts
        if options.match == "auto" and _asks_for_role(
            [t for word, _ in rest for t in _tokens(word)]
        ):
            note = "The directory only says whether a company is hiring, not for which jobs."
            return _Answer({}, read, [note + " Set hiring to true to list them."])
        if plain == ["public"]:
            read["status"], plain = "public", []
        if not plain:
            listed = read or notes or (_COMPANY_NOUNS | {"yc"}) & set(full)
            if options.match == "name" or not listed:
                return only_names(tiers, full, {})
            return _Answer(dict.fromkeys(range(len(companies)), _NO_TIER), read, notes)

        shorter = named(_name_words(" ".join(plain)))
        if exact(shorter) and "".join(map(_stem, plain)) not in topics:
            return only_names(shorter, plain, read)
        tiers = shorter if read else tiers | shorter
        if options.match == "name" or (options.match == "auto" and typed[-1] in _LEGAL):
            return only_names(tiers, plain, read)
        mentions = about(plain)
        topic = 5 in mentions.values()
        if options.match == "auto" and not _pick_labels(" ".join(plain), labels):
            gap = "" if topic else r"\W+"
            if any(seen_as_name(w, mentions, gap) for w in (words, plain)):
                return only_names(tiers, plain, read)
        if topic and "sort" in read:
            tagged = {i: 5 for i, t in mentions.items() if t == 5}
            notes.append("Only companies with this tag or industry are ranked.")
            return _Answer(tagged, read, notes)
        if topic:
            # A company once called Swarm AI beats the tag AI. One once called AI does not.
            own = 1 if len(plain) > 1 else 0
            kept = {
                i: t for i, t in tiers.items() if t <= own or t in (2, 3) and mentions.get(i) != 5
            }
            others = {i: 9 for i in tiers if i not in mentions}
            return _Answer(others | mentions | kept, read, notes, topic=True, name="".join(plain))
        shown = " ".join(plain)
        if options.match == "description" and mentions:
            first = frozenset(i for i in mentions if _side_by_side(plain, companies[i]))
            if len(plain) > 1:
                notes.append(
                    f"{len(first)} profiles have the words {shown} side by side and come first."
                )
            return _Answer(mentions, read, notes, first=first)
        if mentions or tiers:
            notes += [f"No company is listed as exactly {shown}. These contain the words."]
        else:
            notes.append(
                f"No company name or profile has all of these words: {shown}. Try fewer words. Use "
                "city, state or country for a place."
            )
        return _Answer(mentions | tiers, read, [*notes, *like(plain)])

    def _filters(
        self, catalog: _Catalog, options: CompanySearch, notes: list[str]
    ) -> list[tuple[str, Callable[[_Company], bool]]]:
        """Each asked filter as its name and a test. An unknown value fits nothing and says so."""
        tests: list[tuple[str, Callable[[_Company], bool]]] = []

        def add(name: str, test: Callable[[_Company], bool]) -> None:
            tests.append((name, test))

        def add_label(name: str, wanted: str, field: str, labels: Sequence[str]) -> None:
            picked = set(_pick_labels(wanted, labels, starts=True))
            if not picked:
                notes.append(f"The directory has no {name} {wanted}.{_near(wanted, labels)}")
                if name == "industry" and _pick_labels(wanted, catalog.tags):
                    notes.append(f"{wanted} is a tag. Put it in tags.")
            elif {_key(label) for label in picked} != {_key(wanted)} or len(picked) > 1:
                more = f" and {len(picked) - 12} more" if len(picked) > 12 else ""
                notes.append(f"{name} {wanted} covers {', '.join(sorted(picked)[:12])}{more}.")
            add(name, lambda c: not picked.isdisjoint(cast("list[str]", c.facts[field])))

        if options.industry:
            add_label("industry", options.industry, "industries", catalog.industries)
        for tag in options.tags:
            add_label("tag", tag, "tags", catalog.tags)
        if options.batch:
            batches = _batches(options.batch)
            if not any(c.facts["batch"] in batches for c in catalog.companies):
                notes.append(f"No company is listed for batch {options.batch}.")
            add("batch", lambda c: c.facts["batch"] in batches)
        if options.stage:
            add("stage", lambda c: str(c.facts["stage"]).casefold() == options.stage)
        if options.hiring is not None:
            add("hiring", lambda c: c.facts["is_hiring"] is options.hiring)
        if options.top_company is not None:
            add("top_company", lambda c: c.facts["top_company"] is options.top_company)
        if options.nonprofit is not None:
            add("nonprofit", lambda c: c.facts["nonprofit"] is options.nonprofit)
        if options.remote:
            add(
                "remote",
                lambda c: (
                    f"{str(options.remote).title()} Remote" in cast("list[str]", c.facts["regions"])
                ),
            )
        self._add_place(catalog, options, notes, add)
        if options.min_team_size is not None or options.max_team_size is not None:
            low = options.min_team_size or 1
            high = 10**9 if options.max_team_size is None else options.max_team_size
            add("team_size", lambda c: low <= c.size <= high)
        if options.status:
            add("status", lambda c: str(c.facts["status"]).casefold() == options.status)
        return tests

    @staticmethod
    def _add_place(
        catalog: _Catalog,
        options: CompanySearch,
        notes: list[str],
        add: Callable[[str, Callable[[_Company], bool]], None],
    ) -> None:
        state, country = options.state, options.country
        cities: tuple[str, ...] = ()
        within: list[tuple[str, set[str]]] = []
        if options.city:
            city, *rest = [part.strip() for part in options.city.split(",") if part.strip()] or [""]
            cities = _CITIES.get(_key(city), (_key(city),))
            cities += (_key(city),) if rest else ()  # LA, Nigeria is an office line
            if not any(place[0] in cities for c in catalog.companies for place in c.places):
                near = _near(city, (c.title() for c in catalog.cities))
                notes.append(f"No company lists an office in the city {city}.{near}")
            areas = {a for c in catalog.companies for _, names, _ in c.places for a in names}
            for number, part in enumerate(rest, 1):
                homes = set(_country(part, catalog.regions))
                known = homes or _state(part) or _key(part) in areas
                if known or number == len(rest):
                    within.append((_key(part), homes))
                if not known:
                    unused = ", so it was not used" if number < len(rest) else ""
                    notes.append(f"No office line has {part}{unused}.")
        homes = set(_country(country, catalog.regions)) if country else set()
        if country:
            # A code such as LA means different places, so only a full name can be an area.
            area = "" if homes or not catalog.areas[_key(country)] else _key(country)
            within.append((area, homes))
            if not homes and not area:
                near = _near(country, catalog.regions.values())
                notes.append(
                    f"No company lists an office in the country or region {country}.{near}"
                )

        def fits(company: _Company) -> bool:
            regions = set(cast("list[str]", company.facts["regions"]))
            if homes and homes.isdisjoint(regions):
                return False
            if homes and not cities and not state:
                return True
            return any(
                (not cities or city in cities)
                and (not state or (home == _USA and state.casefold() in areas))
                and all(
                    area in areas
                    or home in wanted
                    # A region such as Europe is not on the office line. Only the company shows it.
                    or not (wanted - catalog.home_countries).isdisjoint(regions)
                    for area, wanted in within
                )
                for city, areas, home in company.places
            )

        if within and options.city and not notes and not any(map(fits, catalog.companies)):
            notes.append("No office fits the city, state and country together.")
        if cities or state or country:
            add("location", fits)

    def _search(self, catalog: _Catalog, options: CompanySearch) -> AdapterResult:
        everyone = dict.fromkeys(range(len(catalog.companies)), _NO_TIER)
        answer = self._ask(catalog, options) if options.query else _Answer(everyone, {}, [])

        def meaning(name: str, value: Any) -> Any:
            if name == "city":
                key = _key(value.split(",")[0])
                return _CITIES.get(key, (key,))
            if name == "country":
                return _country(value, catalog.regions)
            return _batches(value) if name == "batch" else value

        for name, value in answer.read.items():
            given = getattr(options, name)
            if given not in (None, "best_match") and meaning(name, given) != meaning(name, value):
                raise InvalidOptions(
                    f"The query says {name} {value} but {name} is set to {given}. Keep one of them"
                )
        asked = options.model_copy(
            update={
                k: v for k, v in answer.read.items() if getattr(options, k) in (None, "best_match")
            }
        )
        notes = answer.notes
        tests = self._filters(catalog, asked, notes)
        failed: Counter[str] = Counter()
        found: list[int] = []
        unsized = 0
        for i in answer.tiers:
            company = catalog.companies[i]
            missed = [name for name, test in tests if not test(company)]
            if not missed:
                found.append(i)
            elif len(missed) == 1:
                failed[missed[0]] += 1
                unsized += missed == ["team_size"] and not company.size
        if unsized:
            notes.append(f"{unsized} more fit but give no team size or a size of 0.")
        if failed["status"] and options.query and options.status:
            notes.append(f"{failed['status']} more fit but have another status.")
        best = min(answer.tiers.values(), default=9)
        if not found and best < 2:
            close = [catalog.companies[i] for i, tier in answer.tiers.items() if tier == best]
            wrong = sorted({name for c in close[:3] for name, test in tests if not test(c)})
            notes.append(
                f"The directory does list {', '.join(_label(c) for c in close[:3])}, but not with "
                f"the filter on {' and '.join(wrong)}."
            )
        elif not found and answer.tiers and (len(tests) > 1 or (tests and options.query)):
            for name, number in failed.most_common(3):
                notes.append(f"Without the {name} filter {number} would fit.")
            if not failed:
                notes.append("No company fits even if you drop any one filter.")
        same_name = [i for i in found if answer.tiers[i] == 0]
        if len(same_name) > 1:
            notes.append(
                f"{len(same_name)} companies share this name. Check the website and batch."
            )
        found.sort(key=self._order(catalog, answer, asked.sort))
        shown = found[options.offset : options.offset + options.limit]
        if any(answer.tiers[i] == 1 for i in shown):
            notes.append(_OTHER_NAME_NOTE)
        if found and not shown:
            notes.append(f"offset is past the last of {len(found)} companies.")
        end = options.offset + len(shown)
        statuses = Counter(str(catalog.companies[i].facts["status"]) for i in found)
        extra: dict[str, JsonValue] = {
            "companies_by_status": {name: number for name, number in statuses.most_common()},
        }
        if options.query:
            extra["filters_read_from_query"] = answer.read
        return self._result(
            catalog,
            [catalog.companies[i] for i in shown],
            len(found),
            notes,
            Page(total=len(found), next_cursor=str(end) if shown and end < len(found) else None),
            extra,
            [_MATCHED_ON.get(answer.tiers[i]) for i in shown] if options.query else None,
        )

    @staticmethod
    def _order(catalog: _Catalog, answer: _Answer, sort: str) -> Callable[[int], tuple[Any, ...]]:
        def order(i: int) -> tuple[Any, ...]:
            company = catalog.companies[i]
            name = (_key(str(company.facts["name"])), i, str(company.facts["name"]))
            year, season = company.batch_order
            if sort == "largest":
                return (-company.size, *name)
            if sort == "smallest":
                return (not company.size, company.size, *name)
            if sort == "newest_batch":
                return (-year, -season, *name)
            if sort == "name":
                return name
            top = company.facts["top_company"] is not True
            tier = answer.tiers[i]
            rank = 1.5 if answer.topic and tier == 5 else tier
            # Flex comes before The Flex Company when Flex was typed.
            spelled = tier == 0 and "".join(_tokens(name[2])) == answer.name
            seen = i in answer.first
            return (not seen, rank, not spelled, not company.live, top, -company.size, *name[:2])

        return order

    def _result(
        self,
        catalog: _Catalog,
        shown: Rows,
        total: int,
        notes: list[str],
        page: Page | None,
        extra: dict[str, JsonValue],
        matched: list[str | None] | None = None,
    ) -> AdapterResult:
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        for number, company in enumerate(shown):
            facts = dict(company.facts)
            if matched:
                facts["matched_on"] = matched[number]
            rows.append(facts)
            items.append(self._primitive(facts))
        if any(not company.live for company in shown):
            notes.append(_STATUS_NOTE)
        return AdapterResult(
            data={
                "companies": rows,
                "count": len(rows),
                "total": total,
                **extra,
                "as_of": catalog.as_of,
                "note": " ".join([*notes, _BASE_NOTE]),
            },
            primitives=items,
            source_urls=[f"{_BASE}/{_COMPANIES}", f"{_BASE}/{_META}"],
            page=page,
        )

    def _primitive(self, facts: dict[str, JsonValue]) -> Organization:
        def text(field: str) -> str | None:
            return cast("str | None", facts[field])

        identifiers = {"yc_slug": str(facts["slug"]), "yc_id": str(facts["yc_id"])}
        if facts["domain"]:
            identifiers["domain"] = str(facts["domain"])
        return Organization(
            id=f"{self.provider_id}:company:{facts['yc_id']}",
            provider=self.provider_id,
            title=str(facts["name"]),
            name=str(facts["name"]),
            summary=text("one_liner"),
            description=text("description"),
            website=text("website"),
            industry=text("subindustry"),
            location="; ".join(cast("list[str]", facts["locations"])) or None,
            url=text("yc_url"),
            identifiers=identifiers,
            labels=cast("list[str]", facts["tags"]),
            attributes={k: v for k, v in facts.items() if k != "description"},
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [StartupDirectoryAdapter(settings, http)]
