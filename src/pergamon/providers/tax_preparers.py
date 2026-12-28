"""Paid tax preparers and their firms, from the files the IRS posts under the public records law.

The Internal Revenue Service (IRS) posts one zipped CSV file per state with everyone who holds an
active preparer tax identification number (PTIN). A row has a name, a business name, a business
address, a phone, a website and credentials. The number itself is not in the files. A few people
typed an employer number into their business name, so anything shaped like a tax number is removed.

The files name people, not firms. Preparers are grouped into firms by business name, website and
phone, with the rule in ``_group``. Cities are written many ways, so ``_cities`` joins spellings
such as FT LAUDERDALE and Fort Lauderdale that share a ZIP code.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
import unicodedata
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher, get_close_matches
from itertools import accumulate, chain
from sys import intern
from typing import Annotated, Any, Literal, cast

from pydantic import AfterValidator, BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import PergamonError, UpstreamError
from pergamon.http import HttpGateway, note_unread
from pergamon.intents.locations import _COUNTRY_ALIAS, _COUNTRY_NAMES
from pergamon.primitives import Observation, Organization, Person, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import BulkFile, Memory, free_memory, read_file

PROVIDER = "irs-tax-preparers"
_HOSTS = ("www.irs.gov",)
_PAGE = "https://www.irs.gov/tax-professionals/ptin-information-and-the-freedom-of-information-act"
_FILE = "https://www.irs.gov/pub/foia/foia-{}-extract.zip"
_MAX_FILE_BYTES = 40_000_000
_MAX_CSV_BYTES = 120_000_000
# The largest file, California, takes about 180 MB once parsed.
_MAX_KEPT_FILES = 3
_LICENSE = (
    "The IRS page states no license and no condition of use. It says the information 'is provided "
    "by the Internal Revenue Service under the Freedom of Information Act'. For holders who get "
    "unwanted email solicitations, the IRS points to Federal Trade Commission guidance on the "
    "CAN-SPAM Act of 2003."
)
_COLUMNS = tuple(
    "LAST_NAME First_NAME MIDDLE_NAME SUFFIX DBA BUS_ADDR_LINE1 BUS_ADDR_LINE2 BUS_ADDR_LINE3 "
    "BUS_ADDR_CITY BUS_ST_CODE BUS_ADDR_ZIP BUS_CNTRY_CDE WEBSITE PROFESSION AFSP_Indicator".split()
)
_ABROAD = "INTERNATIONAL"
_ISLANDS = "TERRITORIES"
_TERRITORIES = {
    "PR": "Puerto Rico",
    "VI": "U.S. Virgin Islands",
    "GU": "Guam",
    "MP": "Northern Mariana Islands",
    "AS": "American Samoa",
    "AE": "Armed Forces Europe",
    "AP": "Armed Forces Pacific",
    "AA": "Armed Forces Americas",
}
# The international file lists more people in these.
_ISLAND_CODES = ("PR", "VI", "GU", "MP", "AS")
_STATE_NAMES = {
    **{code: name.title().replace(" Of ", " of ") for name, code in US_STATES.items()},
    **_TERRITORIES,
    _ISLANDS: "US territories and armed forces",
    _ABROAD: "International",
}
_SLUGS = {
    **{code: name.replace(" ", "-") for name, code in US_STATES.items()},
    "DC": "washington-dc",
    **dict.fromkeys((*_TERRITORIES, _ISLANDS), "us-territories"),
    _ABROAD: "international",
}
# The first three digits of the ZIP codes in each state.
_ZIP_TEXT = (
    "AL=350-369,AK=995-999,AZ=850-865,AR=716-729,CA=900-961,CO=800-816,CT=060-069,DE=197-199,"
    "DC=200-205,FL=320-339,FL=341-349,GA=300-319,GA=398-399,HI=967-968,ID=832-838,IL=600-629,"
    "IN=460-479,IA=500-528,KS=660-679,KY=400-427,LA=700-714,ME=039-049,MD=206-219,MA=010-027,"
    "MA=055-055,MI=480-499,MN=550-567,MS=386-397,MO=630-658,MT=590-599,NE=680-693,NV=889-898,"
    "NH=030-038,NJ=070-089,NM=870-884,NY=005-005,NY=100-149,NC=270-289,ND=580-588,OH=430-459,"
    "OK=730-749,OR=970-979,PA=150-196,RI=028-029,SC=290-299,SD=570-577,TN=370-385,TX=750-799,"
    "TX=733-733,TX=885-885,UT=840-847,VT=050-054,VT=056-059,VA=201-201,VA=220-246,WA=980-994,"
    "WV=247-268,WI=530-549,WY=820-831,PR=006-007,VI=008-008,PR=009-009,AE=090-099,AA=340-340,"
    "AP=962-966,TERRITORIES=969-969"
)
_ZIP_STATES = {
    f"{number:03d}": state
    for state, span in (pair.split("=") for pair in _ZIP_TEXT.split(","))
    for number in range(int(span[:3]), int(span[4:]) + 1)
} | {"96799": "AS"}

Credential = Literal[
    "CPA",
    "enrolled agent",
    "attorney",
    "state regulated tax preparer",
    "certifying acceptance agent",
    "enrolled actuary",
    "enrolled retirement plan agent",
]
# The codes in the files. IRS Form W-12, where people enter them, has the full names.
_CREDENTIALS: dict[str, Credential] = {
    "CPA": "CPA",
    "EA": "enrolled agent",
    "ATTY": "attorney",
    "SRTP": "state regulated tax preparer",
    "CAA": "certifying acceptance agent",
    "EAC": "enrolled actuary",
    "ERPA": "enrolled retirement plan agent",
}
_CREDENTIAL_WORDS = {
    **{code.casefold(): name for code, name in _CREDENTIALS.items()},
    **{name.casefold(): name for name in _CREDENTIALS.values()},
    "certified public accountant": "CPA",
    "lawyer": "attorney",
}
_LEGAL = frozenset(
    "and the llc llp lllp lp inc incorporated pc pa pllc plc ltd limited co corp corporation "
    "company psc apc".split()
)
# Written in the business name by people who have none.
_NO_NAME = frozenset(
    "self selfemployed selfemployment none na no nil nobusiness notapplicable individual personal "
    "personaluse retired unemployed myself same home soleproprietor soleproprietorship sole "
    "independent independentcontractor freelance contractor employee individualtaxpreparer "
    "selfpreparer selfemployedtaxpreparer selftaxpreparer selftax taxpreparer incometaxpreparer "
    "taxpro taxpros taxprofessional taxpreparation incometaxpreparation cpa ea enrolledagent "
    "attorney accountant tax taxes lawfirm accountingfirm cpafirm publicaccountingfirm "
    "certifiedpublicaccountant certifiedpublicaccountants".split()
)
# A name made only of these, such as Professional Tax Service, belongs to many unrelated firms.
_COMMON = frozenset(
    "a1 accounting accountant accountants advisors advisory all associates bookkeeping business "
    "cpa cpas consulting consultants ea express financial firm fast group income insurance "
    "multi multiservices my notary of office online payroll prep preparation preparer preparers "
    "pro pros professional professionals quick services service solution solutions tax taxes "
    "your 1 1st first best premier center time".split()
)
# Sites that many unrelated people use, or that people type when they have none.
_SHARED_SITES = re.compile(
    r"(?:^|\.)(?:1040\.com|aol\.com|bit\.ly|business\.site|calendly\.com|facebook\.com|g\.co"
    r"|gmail\.com|google\.com|goo\.gl|hotmail\.com|instagram\.com|irs\.gov|linkedin\.com"
    r"|linktr\.ee|na\.com|none\.com|outlook\.com|share\.google|square\.site|taxplanningtoday\.com"
    r"|tiktok\.com|twitter\.com|x\.com|yahoo\.com|yelp\.com|youtube\.com)$"
)
_HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}")
# Employer, personal and preparer numbers. Some people type one into the business name.
_TAX_NUMBER = re.compile(
    r"\W*(?:\b(?:FE?IN|EIN|SSN|ITIN|PTIN|TIN|tax id)\b[\s:#.(-]*)?"
    r"(?<![\w-])(?:\d{2}[- ]\d{7}|\d{3}([- ])\d{2}\1\d{4}|\d{9}|P[- ]?\d{8})(?![\w-])\)?",
    re.IGNORECASE,
)
_PO_BOX = re.compile(r"\b(?:p\W*o\W*b(?:ox)?|post office box)\b|^box \d", re.IGNORECASE)
# What people type for a city that the files spell out.
_CITY_NAMES = {
    "nyc": "newyork",
    "newyorkcity": "newyork",
    "manhattan": "newyork",
    "sf": "sanfrancisco",
    "philly": "philadelphia",
    "bengaluru": "bangalore",
    "gurgaon": "gurugram",
    "ciudaddemexico": "mexicocity",
    "cdmx": "mexicocity",
}
_DIRECTIONS = frozenset("n s e w north south east west ne nw se sw".split())
# Words that end a street name. People leave them out or shorten them.
_STREET_ENDS = frozenset(
    "street st str road rd avenue ave av boulevard blvd drive dr lane ln court ct place pl parkway "
    "pkwy pky circle cir square sq terrace ter trail trl way freeway fwy expressway expy expwy "
    "frwy highway hwy turnpike tpke pike plaza plz".split()
)
_UNIT = re.compile(
    r"[,#]|\b(?:suite|ste|unit|apt|building|bldg|room|rm|fl|floor)(?:\b|(?=\d))"
    r"|\b\d+(?:st|nd|rd|th)? ?(?:fl|floor)\b"
)
_APARTMENT = re.compile(r"\bapt(?:\b|\d)|\bapartment\b", re.IGNORECASE)
_TITLES = frozenset("mr mrs ms miss dr jr sr ii iii iv cpa ea esq".split())
_FEW = 3
_BASE_NOTE = (
    "The IRS lists people with an active preparer tax identification number. A listing does not "
    "prove quality, that a person is taking clients or that a firm is still open. A blank "
    "credential means none is listed. Confirm a CPA or attorney with the state board. The files "
    "have no email addresses."
)
_LABEL_NOTE = (
    "Many preparers work alone and give a home address or their own phone. address_may_be_home and "
    "phone_may_be_personal are true when fewer than three preparers in the file give the same one. "
    "An address with an apartment is always marked."
)
_FIRM_NOTE = (
    "The IRS does not list firms. Preparers count as one firm when they give the same business "
    "name in the same city. Cities count together when more than half of the websites given with "
    "the name are one site and people in two cities give it. Names with the same main website "
    "count together too. A general name such as Tax Services needs the same website, or the same "
    "city and phone. Someone without a "
    "business name joins the firm with the same website or phone, or else counts alone. One firm "
    "can still show up twice, and two firms with the same name in one city count as one. "
    "preparers counts the area searched and preparers_in_file counts the whole file."
)
_ABROAD_NOTE = (
    "The international file has no phone numbers. Some of its rows carry a wrong country code."
)


def _fold(text: str) -> str:
    """Lower-case words without accents or punctuation. O'Brien and OBRIEN give the same."""
    if not text.isascii():
        text = "".join(
            c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)
        )
    return " ".join(re.findall(r"\w+", re.sub(r"['.`\u2019]", "", text.casefold())))


def _joined(text: str) -> str:
    return _fold(text).replace(" ", "")


def _city_key(text: str) -> str:
    key = _joined(text)
    return _CITY_NAMES.get(key, key)


def _firm_words(name: str) -> tuple[str, ...]:
    """The words that tell firms apart. H & R Block, Inc. gives h, r and block."""
    words = re.split(r"\bd ?b ?a\b", _fold(name))[-1].split() or _fold(name).split()
    return tuple(word for word in words if word not in _LEGAL) or tuple(words)


def _has_letters(value: str) -> str:
    if not _fold(value):
        raise ValueError("Use a name with letters or digits")
    return value


_Typed = Annotated[str, AfterValidator(_has_letters)]


def _host(website: str) -> str:
    """The domain in a typed website, or nothing when there is none."""
    text = re.sub(r"^https?:/*", "", website.casefold().strip())
    host = re.split(r"[/?#:\s]", text)[0].removeprefix("www.")
    return host if _HOST.fullmatch(host) else ""


def _digits(phone: str) -> str:
    """Ten digits of a US number, or nothing. Repeated digits such as 9999999999 are fillers."""
    digits = re.sub(r"\D", "", phone)
    digits = digits[1:] if len(digits) == 11 and digits[0] == "1" else digits
    return digits if len(digits) == 10 and digits[0] > "1" and len(set(digits)) > 1 else ""


def _shown_phone(phone: str) -> str | None:
    digits = _digits(phone)
    if digits:
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    # Nine digits may be a tax number typed in the wrong box.
    found = re.sub(r"\D", "", phone)
    return phone if len(found) != 9 and len(set(found)) > 1 else None


def _zip_state(code: str) -> str | None:
    return _ZIP_STATES.get(code, _ZIP_STATES.get(code[:3]))


def _state_code(text: str) -> str | None:
    words = _fold(text)
    if words.upper() in _SLUGS:
        return words.upper()
    if words in ("washington dc", "washington d c", "d c"):
        return "DC"
    if words in ("foreign", "abroad", "outside the us", "outside the united states"):
        return _ABROAD
    if words in ("us territories", "territories", "armed forces", "military"):
        return _ISLANDS
    if words == "virgin islands":
        return "VI"
    return next((code for code, name in _STATE_NAMES.items() if _fold(name) == words), None)


def _country_code(text: str) -> str | None:
    if text.upper() in _COUNTRY_NAMES:
        return text.upper()
    return _COUNTRY_ALIAS.get(text.casefold())


class _Where(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "State or territory as a name or two letters, such as Texas, DC or Puerto Rico. "
            "International means addresses outside the US. Not needed with a zip, a country or a "
            "city such as Austin, TX."
        ),
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description="City of the business address, such as Austin or Austin, TX.",
    )
    zip: str | None = Field(
        default=None,
        max_length=20,
        description="Five-digit ZIP code, or its first three digits for the area around it.",
    )
    country: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="Country of an address outside the US, such as India or GB.",
    )
    credentials: list[Credential] = Field(
        default_factory=list,
        max_length=7,
        description=(
            "Keep people with any of these credentials. CPA, EA and lawyer also work as input."
        ),
    )

    @field_validator("state")
    @classmethod
    def _known_state(cls, value: str | None) -> str | None:
        if value and not _state_code(value):
            raise ValueError("Use a US state or territory such as Texas or TX, or International")
        return _state_code(value) if value else None

    @field_validator("zip")
    @classmethod
    def _five_digits(cls, value: str | None) -> str | None:
        if value and not re.fullmatch(r"\d{3}|\d{5}(-?\d{4})?", value):
            raise ValueError("Use a five-digit ZIP code such as 78701, or its first three digits")
        return value[:5] if value else None

    @field_validator("country")
    @classmethod
    def _known_country(cls, value: str | None) -> str | None:
        if value and not _country_code(value):
            raise ValueError("Use a country name such as India or its two-letter code")
        return _country_code(value) if value else None

    @field_validator("credentials", mode="before")
    @classmethod
    def _known_credentials(cls, value: Any) -> Any:
        values = [value] if isinstance(value, str) else value
        if not isinstance(values, list):
            return values

        def known(text: str) -> str:
            words = _fold(text)
            return _CREDENTIAL_WORDS.get(
                words, _CREDENTIAL_WORDS.get(words.removesuffix("s"), text)
            )

        return [known(v) if isinstance(v, str) else v for v in values]

    @model_validator(mode="after")
    def _one_state(self) -> _Where:
        """Read the state from the city, ZIP code or country when it is not given."""
        found = self.state
        if self.city and "," in self.city:
            city, _, rest = self.city.rpartition(",")
            code = _state_code(rest)
            if code and city.strip():
                if found and found != code:
                    raise ValueError("city and state name different states. Keep one of them")
                found, self.city = code, city.strip()
        if self.country == "US":
            raise ValueError("Use state for US addresses. country is for addresses abroad")
        if self.country and found not in (None, _ABROAD):
            raise ValueError("country works with addresses abroad only. Leave out state")
        found = found or (_ABROAD if self.country else None)
        self.state = found or _zip_state(self.zip or "")
        if self.zip and not self.state:
            raise ValueError(f"ZIP {self.zip} is not a known US ZIP code")
        return self


class _Search(_Where):
    website: str | None = Field(
        default=None,
        min_length=4,
        max_length=300,
        description="Website the preparer gave, such as hrblock.com.",
    )
    phone: str | None = Field(
        default=None,
        min_length=10,
        max_length=30,
        description="Ten-digit business phone, in any format.",
    )
    has_phone: bool | None = Field(
        default=None, description="true for listings with a phone, false for those without."
    )
    has_website: bool | None = Field(
        default=None, description="true for listings with a website, false for those without."
    )
    limit: int = Field(default=20, ge=1, le=100, description="How many results to return.")
    offset: int = Field(default=0, ge=0, le=100_000, description="How many results to skip.")

    @field_validator("website")
    @classmethod
    def _real_site(cls, value: str | None) -> str | None:
        if value and not _host(value):
            raise ValueError("Use a website such as hrblock.com")
        return _host(value) if value else None

    @field_validator("phone")
    @classmethod
    def _real_phone(cls, value: str | None) -> str | None:
        if value and not _digits(value):
            raise ValueError("Use a ten-digit US phone number")
        return _digits(value) if value else None

    @model_validator(mode="after")
    def _needs_state(self) -> _Search:
        if not self.state:
            raise ValueError(
                "Give a state, a zip or a city such as Austin, TX. The IRS posts one file per state"
            )
        return self


_FIRM = (
    "Business name, such as H&R Block. Spacing, punctuation and endings such as LLC do not matter. "
    "Words may be in any order."
)


class PreparerSearch(_Search):
    name: _Typed | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="Name of the person, in any order. A last name alone works.",
    )
    firm: _Typed | None = Field(default=None, min_length=2, max_length=150, description=_FIRM)
    has_credential: bool | None = Field(
        default=None, description="true for people with any credential, false for those with none."
    )
    filing_season_program: bool | None = Field(
        default=None,
        description=(
            "true for people in the IRS Annual Filing Season Program, false for everyone else."
        ),
    )
    min_firm_preparers: int | None = Field(
        default=None, ge=1, le=100_000, description="Fewest preparers in the firm, in the state."
    )
    max_firm_preparers: int | None = Field(
        default=None,
        ge=1,
        le=100_000,
        description="Most preparers in the firm, in the state. Use 1 for people who work alone.",
    )
    sort: Literal["last_name", "largest_firm", "smallest_firm"] = Field(
        default="last_name", description="Order of the people."
    )

    @model_validator(mode="after")
    def _ordered(self) -> PreparerSearch:
        if (self.min_firm_preparers or 1) > (self.max_firm_preparers or 100_000):
            raise ValueError("min_firm_preparers is larger than max_firm_preparers")
        return self


class FirmSearch(_Search):
    firm: _Typed | None = Field(default=None, min_length=2, max_length=150, description=_FIRM)
    min_preparers: int | None = Field(
        default=None, ge=1, le=100_000, description="Fewest preparers in the area searched."
    )
    max_preparers: int | None = Field(
        default=None, ge=1, le=100_000, description="Most preparers in the area searched."
    )
    sort: Literal["preparers", "name"] = Field(
        default="preparers",
        description=(
            "preparers puts the firms with most preparers first. With credentials set it counts "
            "only the people who have one of them."
        ),
    )

    @model_validator(mode="after")
    def _ordered(self) -> FirmSearch:
        if (self.min_preparers or 1) > (self.max_preparers or 100_000):
            raise ValueError("min_preparers is larger than max_preparers")
        return self


class AreaRank(_Where):
    group_by: Literal["city", "zip", "state"] = Field(
        default="city",
        description=(
            "city and zip rank places inside one state. state compares all states and territories "
            "and takes no place."
        ),
    )
    rank_by: Literal["preparers", "firms"] = Field(
        default="preparers",
        description="What to count. firms works with city and zip only.",
    )
    firm: _Typed | None = Field(default=None, min_length=2, max_length=150, description=_FIRM)
    limit: int = Field(default=20, ge=1, le=100, description="How many places to return.")
    offset: int = Field(default=0, ge=0, le=100_000, description="How many places to skip.")

    @model_validator(mode="after")
    def _fits_group(self) -> AreaRank:
        if self.group_by == "state":
            if self.state or self.city or self.zip or self.firm or self.rank_by == "firms":
                raise ValueError(
                    "group_by state takes only credentials. Use city or zip with a state for a "
                    "firm, a place or a count of firms"
                )
        elif not self.state:
            raise ValueError("Give a state, or set group_by to state to compare all states")
        return self


@dataclass(frozen=True, slots=True)
class _Preparer:
    first: str
    middle: str
    last: str
    suffix: str
    business: str | None
    street: str | None
    place: str  # names the building, for counting who shares it
    city: str
    city_key: str
    state: str
    zip: str
    country: str
    phone: str
    phone_text: str | None
    website: str | None
    host: str
    credentials: tuple[str, ...]
    season: bool

    @property
    def site(self) -> str:
        return "" if _SHARED_SITES.search(self.host) else self.host

    @property
    def name(self) -> str:
        return " ".join(part for part in (self.first, self.middle, self.last, self.suffix) if part)


@dataclass(frozen=True, slots=True)
class _Firm:
    rows: list[int]
    # Each business name used, most common first: its key, its spelling and its count.
    names: list[tuple[str, str, int]]


@dataclass(frozen=True, slots=True)
class _File:
    people: list[_Preparer]
    firms: list[_Firm]
    firm_of: list[int]
    phones: Counter[str]
    places: Counter[str]
    cities: dict[str, str]  # joined spelling to the joined spelling used here
    url: str
    slug: str
    file_date: str | None
    posted: str | None


def _rows(file: BulkFile) -> tuple[Iterator[dict[str, str]], str | None]:
    """The rows of one zipped file, and the date the IRS made it."""
    try:
        with zipfile.ZipFile(io.BytesIO(file.content)) as archive:
            info = next(i for i in archive.infolist() if i.filename.casefold().endswith(".csv"))
            if info.file_size > _MAX_CSV_BYTES:
                raise UpstreamError("The IRS file is larger than expected")
            content = archive.read(info)
    except StopIteration:
        raise UpstreamError("The IRS file has no CSV file inside") from None
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as error:
        raise UpstreamError("The IRS returned a ZIP file that cannot be read") from error
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("cp1252", "replace")
    reader = csv.reader(io.StringIO(text, newline=""))
    head = next(reader, [])
    if missing := [column for column in _COLUMNS if column not in head]:
        raise UpstreamError(f"The IRS changed its preparer file. Missing: {missing}")

    def read() -> Iterator[dict[str, str]]:
        for cells in reader:
            if len(cells) != len(head):
                raise UpstreamError("The IRS returned a damaged preparer file")
            yield dict(zip(head, map(str.strip, cells), strict=True))

    made = info.date_time
    return read(), "{:04d}-{:02d}-{:02d}".format(*made[:3]) if made[0] > 1980 else None


def _credentials(text: str) -> tuple[str, ...]:
    """Full names of the credentials. A code the IRS adds later stays as published."""
    codes = [code.strip().upper() for code in text.split(",") if code.strip()]
    return tuple(_CREDENTIALS.get(code, code) for code in codes)


def _check_codes(texts: Iterable[str]) -> None:
    """Raise when people have credentials and not one is written the way it was."""
    codes = {code.strip().upper() for text in texts for code in text.split(",")} - {""}
    if codes and codes.isdisjoint(_CREDENTIALS):
        raise UpstreamError(
            f"The IRS changed how it writes credentials, for example to {min(codes)!r}, so this is "
            "not evidence that nobody has one"
        )


def _inside(short: str, long: str) -> bool:
    """Whether short is long with letters left out, as in ftlauderdale for fortlauderdale."""
    letters = iter(long)
    return all(letter in letters for letter in short)


def _cuts(short: Sequence[str], long: Sequence[str]) -> bool:
    """Whether the words of a city are those of another one cut short.

    Ft Lauderdale cuts Fort Lauderdale, W Hampton Bch cuts Westhampton Beach and WDM has the
    initials of West Des Moines. Hazleton does not cut Hazle Township.
    """
    if not short or not long:
        return not short and not long
    for n in range(1, len(short) + 1):
        word = "".join(short[:n])
        if word[0] == long[0][0] and _inside(word, long[0]) and _cuts(short[n:], long[1:]):
            return True
    return any(
        short[0] == "".join(word[0] for word in long[:n]) and _cuts(short[1:], long[n:])
        for n in range(2, len(long) + 1)
    )


def _cities(rows: Sequence[tuple[str, str]], spelled: Mapping[str, str]) -> dict[str, str]:
    """Map each spelling of a city to one spelling, from pairs of ZIP code and joined city name.

    Two spellings in the same ZIP code are one city when one cuts each word of the other, or when a
    rare one is almost the same. A name that only adds words stays apart, because Miami Beach is not
    Miami and East Ellijay is not Ellijay. ``spelled`` has the words of each name.
    """
    totals = Counter(city for _, city in rows)
    small = {"of", "the", "in", "and", "by"}
    words = {city: [w for w in _fold(spelled[city]).split() if w not in small] for city in totals}
    by_zip: defaultdict[str, set[str]] = defaultdict(set)
    for code, city in rows:
        by_zip[code].add(city)
    votes: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for names in by_zip.values():
        ordered = sorted((name for name in names if name), key=lambda n: (-len(n), -totals[n], n))
        for number, long in enumerate(ordered):
            for short in ordered[number + 1 :]:
                if short[0] != long[0] or long.startswith(short) or long.endswith(short):
                    continue
                rare, usual = sorted((short, long), key=lambda n: totals[n])
                if _cuts(words[short], words[long]) and totals[long] * 20 >= totals[short]:
                    votes[short][long] += totals[long]
                elif totals[rare] * 10 <= totals[usual] and (
                    _cuts(words[short], words[long])
                    or SequenceMatcher(None, rare, usual).ratio() >= 0.85
                ):
                    votes[rare][usual] += totals[usual]
    chosen = {name: name for name in totals}
    for name, options in votes.items():
        chosen[name] = options.most_common(1)[0][0]
    for name in chosen:
        seen = {name}
        while chosen[name] != chosen[chosen[name]] and chosen[chosen[name]] not in seen:
            seen.add(chosen[name])
            chosen[name] = chosen[chosen[name]]
    return chosen


def _main_site(sites: Counter[str]) -> str:
    """The website that more than half give, or nothing. forvis.com and us.forvis.com are one."""
    owner = {site: max(site.split(".")[:-1], key=len).replace("-", "") for site in sites}
    owners: Counter[str] = Counter()
    for site, number in sites.items():
        owners[owner[site]] += number
    top, most = owners.most_common(1)[0]
    if most * 2 <= owners.total():
        return ""
    return next(site for site, _ in sites.most_common() if owner[site] == top)


def _group(people: Sequence[_Preparer]) -> tuple[list[_Firm], list[int]]:
    """Put preparers into firms by business name, then website, then phone.

    The same name in one city is one firm. A website that most people with the name give joins the
    cities, when people in two of them give it. A general name such as Tax Services is one firm only
    with the same website or phone.
    """
    words: dict[str, tuple[str, ...]] = {}
    names: list[str] = []
    for person in people:
        text = person.business or ""
        if text not in words:
            words[text] = _firm_words(text) if text else ()
        name = "".join(words[text])
        names.append("" if name in _NO_NAME else name)
    common = {"".join(w) for w in words.values() if _COMMON.issuperset(w)}
    givers = Counter(person.site for person in people if person.site)
    site_names: defaultdict[str, Counter[str]] = defaultdict(Counter)
    name_sites: defaultdict[tuple[str, ...], Counter[str]] = defaultdict(Counter)
    site_cities: defaultdict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for person, name in zip(people, names, strict=True):
        if name and name not in common and person.site:
            site_names[person.site][name] += 1
            name_sites[name,][person.site] += 1
            name_sites[name, person.city_key, person.country][person.site] += 1
            site_cities[name, person.site].add((person.city_key, person.country))
    main = {}
    for whose, sites in name_sites.items():
        site = _main_site(sites)
        if givers[site] > 1 and (len(whose) > 1 or len(site_cities[whose[0], site]) > 1):
            main[whose] = site
    # A firm with two websites goes under the one its main name uses.
    home = {site: main.get((used.most_common(1)[0][0],), site) for site, used in site_names.items()}

    keys: list[tuple[str, ...] | None] = []
    phones: defaultdict[str, Counter[tuple[str, ...]]] = defaultdict(Counter)
    for person, name in zip(people, names, strict=True):
        site = main.get((name,)) or main.get((name, person.city_key, person.country), "")
        if (not name or name in common) and givers[person.site] > 1:
            site = person.site
        key: tuple[str, ...] | None = None
        if site:
            key = ("site", home.get(site, site))
        elif name:
            # Tax Services in the same city says little, so it also takes the same phone.
            also = person.phone or str(len(keys)) if name in common else ""
            key = ("name", name, person.city_key, person.country, also)
        if key and person.phone:
            phones[person.phone][key] += 1
        keys.append(key)
    numbers: dict[tuple[str, ...], int] = {}
    members: list[list[int]] = []
    firm_of: list[int] = []
    for i, (person, known) in enumerate(zip(people, keys, strict=True)):
        if known is None and person.phone in phones:
            known = phones[person.phone].most_common(1)[0][0]
        known = known or (("phone", person.phone) if person.phone else ("row", str(i)))
        number = numbers.setdefault(known, len(numbers))
        if number == len(members):
            members.append([])
        members[number].append(i)
        firm_of.append(number)
    firms = []
    for rows in members:
        spellings: defaultdict[str, Counter[str]] = defaultdict(Counter)
        for i in rows:
            if names[i]:
                spellings[names[i]][people[i].business or ""] += 1
        used = sorted(spellings.items(), key=lambda pair: -pair[1].total())
        firms.append(_Firm(rows, [(key, _best(count), count.total()) for key, count in used]))
    return firms, firm_of


def _best(spellings: Counter[str]) -> str:
    """The most common spelling. On a tie, one that is not all capitals."""
    return max(spellings, key=lambda text: (spellings[text], not text.isupper(), text))


def _building(street: str, code: str) -> str:
    """One key for one building, so 1011 Centre Rd and 1011 E Centre Road Suite 3 agree."""
    whole = street.casefold()
    number, *rest = (_fold(_UNIT.split(whole)[0]) or _fold(whole) or "none").split()
    rest = [word for word in rest if word not in _DIRECTIONS] or rest
    end = next((n for n, word in enumerate(rest) if n and word in _STREET_ENDS), len(rest))
    return " ".join([number, *rest[:end], code])


def _parse(file: BulkFile, slug: str) -> _File:
    rows, file_date = _rows(file)
    raw = list(rows)
    if not raw:
        raise UpstreamError("The IRS returned an empty preparer file")
    # Only the international file is published without phone numbers.
    if slug != "international" and "BUS_PHNE_NBR" not in raw[0]:
        raise UpstreamError("The IRS changed its preparer file. Missing: ['BUS_PHNE_NBR']")
    _check_codes({row["PROFESSION"] for row in raw})
    joined = {text: _joined(text) for text in {row["BUS_ADDR_CITY"] for row in raw}}
    spelled: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for row in raw:
        spelled[joined[row["BUS_ADDR_CITY"]]][row["BUS_ADDR_CITY"].title()] += 1
    titles = {city: _best(count) for city, count in spelled.items()}
    cities = _cities(
        [(row["BUS_ADDR_ZIP"][:5], joined[row["BUS_ADDR_CITY"]]) for row in raw], titles
    )
    for name, chosen in cities.items():
        cities[name] = _CITY_NAMES.get(chosen, chosen)
        titles.setdefault(cities[name], titles[chosen])

    def clean(text: str) -> str:
        return " ".join(_TAX_NUMBER.sub(" ", text).split()) if text else ""

    people = []
    for row in raw:
        city = cities[joined[row["BUS_ADDR_CITY"]]]
        lines = [clean(row[f"BUS_ADDR_LINE{n}"]) for n in (1, 2, 3)]
        # Some people repeat the city on a line of its own.
        lines = [line for line in lines if line and _joined(line) not in (city, "")]
        code = row["BUS_ADDR_ZIP"].rstrip("-")
        site = "" if _TAX_NUMBER.search(row["WEBSITE"]) else row["WEBSITE"]
        phone = row.get("BUS_PHNE_NBR", "")
        people.append(
            _Preparer(
                first=intern(clean(row["First_NAME"])),
                middle=intern(clean(row["MIDDLE_NAME"])),
                last=intern(clean(row["LAST_NAME"])),
                suffix=intern(row["SUFFIX"]),
                business=intern(clean(row["DBA"])) or None,
                street=", ".join(lines) or None,
                place=intern(_building(lines[0], code[:5])) if lines else "",
                city=intern(titles[city]),
                city_key=intern(city),
                state=intern(row["BUS_ST_CODE"]),
                zip=intern(code),
                country=intern(row["BUS_CNTRY_CDE"] or "US"),
                phone=intern(_digits(phone)),
                phone_text=_shown_phone(phone) if phone else None,
                website=intern(site) or None,
                host=intern(_host(site)),
                credentials=_credentials(row["PROFESSION"]),
                season=row["AFSP_Indicator"].upper() == "Y",
            )
        )
    firms, firm_of = _group(people)
    return _File(
        people=people,
        firms=firms,
        firm_of=firm_of,
        phones=Counter(p.phone for p in people if p.phone),
        places=Counter(p.place for p in people if p.place),
        cities=cities,
        url=file.source_url,
        slug=slug,
        file_date=file_date,
        posted=file.modified.date().isoformat() if file.modified else None,
    )


def _count(
    file: BulkFile, *, abroad: bool = False
) -> tuple[Counter[tuple[str, tuple[str, ...]]], str | None]:
    """How many people each state has with each set of credentials.

    Of the international file it counts only the people in US territories.
    """
    rows, file_date = _rows(file)
    first = next(rows, None)
    if first is None:
        raise UpstreamError("The IRS returned an empty preparer file")
    place = "BUS_CNTRY_CDE" if abroad else "BUS_ST_CODE"
    plain = Counter(
        (row[place], row["PROFESSION"])
        for row in chain([first], rows)
        if not abroad or row[place] in _ISLAND_CODES
    )
    _check_codes({held for _, held in plain})
    return Counter({(s, _credentials(p)): n for (s, p), n in plain.items()}), file_date


def _name_fit(name: str, own: Sequence[str], wanted: Sequence[str]) -> int | None:
    """0 for the same business name, 1 when the typed words are in it, nothing otherwise.

    Words may be run together, as in Oak Moor for Oakmoor, but not cut. Tax Man is not in Tax
    Management. Smith is in Smith's Tax Service, and Vale is in Vale LLC DBA H&R Block.
    """
    key, whole = "".join(wanted), "".join(own)
    if key == whole:
        return 0
    ends = set(accumulate(map(len, own), initial=0)) if key in whole else set[int]()
    if set(wanted) <= set(own) or any(
        whole.startswith(key, start) and start + len(key) in ends for start in ends
    ):
        return 1
    bare = _fold(re.sub(r"['`\u2019]s\b", "", name, flags=re.IGNORECASE))
    others = {bare, re.split(r"\bd ?b ?a\b", bare)[0].strip()} - {_fold(name), ""}
    fits = (_name_fit(other, _firm_words(other), wanted) for other in others)
    return 1 if any(fit is not None for fit in fits) else None


def _person_words(name: str) -> list[str]:
    last, comma, first = name.partition(",")
    if comma and _fold(first) not in _TITLES:
        name = f"{first} {last}"
    words = _fold(name).split()
    return [word for word in words if word not in _TITLES] or words


def _is_person(person: _Preparer, words: Sequence[str]) -> bool:
    """Whether typed words name this person. The files rarely give a middle name."""
    first, middle, last = (_fold(part) for part in (person.first, person.middle, person.last))
    whole = "".join(words)
    orders = ((last,), (first, last), (last, first), (first, middle, last), (last, first, middle))
    if any(whole == "".join(order).replace(" ", "") for order in orders):
        return True
    own = f"{first} {middle} {last}".split()

    def fits(word: str) -> bool:
        return word in own or (len(word) == 1 and any(part[0] == word for part in own))

    if len(words) > 2 and not middle:
        return fits(words[0]) and fits(words[-1]) and any(w in last.split() for w in words)
    return all(map(fits, words)) and any(w in own for w in words)


_Test = tuple[str, Callable[[int], bool]]


def _keep(rows: Iterable[int], tests: Sequence[_Test]) -> tuple[list[int], Counter[str]]:
    """The rows that pass every test, and how many fail only one, by its name."""
    kept, missed = [], Counter[str]()
    for i in rows:
        failed = ""
        for name, test in tests:
            if not test(i):
                if failed:
                    break
                failed = name
        else:
            if failed:
                missed[failed] += 1
            else:
                kept.append(i)
    return kept, missed


def _why_empty(missed: Counter[str], what: str, asked: Sequence[_Test]) -> list[str]:
    if missed:
        return [
            f"Without the {name} filter the number of {what} is {n:,}."
            for name, n in missed.most_common(3)
        ]
    return [f"No {what} fit even without any one filter."] if len(asked) > 1 else []


def _tally(people: Iterable[_Preparer]) -> dict[str, JsonValue]:
    found = Counter(credential for person in people for credential in person.credentials)
    return {name: count for name, count in found.most_common()}


class TaxPreparersAdapter(SourceAdapter):
    provider_id = PROVIDER

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        super().__init__()
        self._settings = settings
        self._http = http
        self._memory = Memory()
        self._kept: set[str] = set()
        self._counts = Memory()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="IRS tax preparers",
            description=(
                "People with an active IRS preparer number, about 785,000 in all, with business "
                "name, address, phone, website and credentials. Also groups them into firms. "
                "The IRS says it updates the files bi-annually."
            ),
            homepage=_PAGE,
            license=_LICENSE,
            attribution="Internal Revenue Service, PTIN information under the FOIA",
            capabilities=(
                CapabilityDescriptor(
                    id="preparers.search",
                    summary=(
                        "Find CPAs, enrolled agents, tax attorneys and other paid tax preparers in "
                        "a city, ZIP code or state, with business phone, website, address and firm."
                    ),
                    input_model=PreparerSearch,
                ),
                CapabilityDescriptor(
                    id="firms.search",
                    summary=(
                        "Find tax and accounting firms in a city, ZIP code or state, and see how "
                        "many tax preparers, CPAs and enrolled agents each has, with phone and "
                        "website."
                    ),
                    input_model=FirmSearch,
                ),
                CapabilityDescriptor(
                    id="areas.rank",
                    summary=(
                        "Which cities, ZIP codes or states have the most tax preparers, CPAs, "
                        "enrolled agents or tax firms? For sales territory planning."
                    ),
                    input_model=AreaRank,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"preparers.search", "firms.search", "areas.rank"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, AreaRank) and options.group_by == "state":
            return await self._states(options)
        where = cast(_Where, options)
        slug = _SLUGS[str(where.state)]
        if slug not in self._kept and len(self._kept) >= _MAX_KEPT_FILES:
            self._memory, self._kept = Memory(), set()
        self._kept.add(slug)
        file = await self._memory.remember(slug, lambda: self._load(slug))
        if isinstance(options, PreparerSearch):
            return await asyncio.to_thread(self._preparers, file, options)
        if isinstance(options, FirmSearch):
            return await asyncio.to_thread(self._firms, file, options)
        return await asyncio.to_thread(self._areas, file, cast(AreaRank, options))

    async def _read(self, slug: str) -> BulkFile:
        return await read_file(
            self._http,
            self._settings,
            provider="The IRS",
            url=_FILE.format(slug),
            allowed_hosts=_HOSTS,
            max_bytes=_MAX_FILE_BYTES,
        )

    async def _load(self, slug: str) -> _File:
        parsed = await asyncio.to_thread(_parse, await self._read(slug), slug)
        free_memory()
        return parsed

    @staticmethod
    def _place(file: _File, where: _Where, notes: list[str]) -> list[_Test]:
        """The tests for the place asked, with a note when the file does not have it."""
        people, tests = file.people, list[_Test]()
        if where.state in _TERRITORIES:
            tests.append(("state", lambda i: people[i].state == where.state))
            if where.state in _ISLAND_CODES:
                notes.append(
                    f"The international file lists more people in {_STATE_NAMES[where.state]}. Set "
                    f"country to {where.state} to read them."
                )
        if where.country:
            tests.append(("country", lambda i: people[i].country == where.country))
            if not any(p.country == where.country for p in people):
                notes.append(f"The file has no address in {_COUNTRY_NAMES[where.country]}.")
        if where.zip:
            tests.append(("zip", lambda i: people[i].zip.startswith(str(where.zip))))
            home = _zip_state(where.zip)
            if home and _SLUGS[home] != file.slug:
                notes.append(f"ZIP {where.zip} is in {_STATE_NAMES[home]}, not in this file.")
            elif not any(p.zip.startswith(where.zip) for p in people):
                notes.append(f"No preparer gives an address in ZIP {where.zip}.")
        if where.city:
            typed = _city_key(where.city)
            titles = {p.city_key: p.city for p in people}
            city = typed if typed in titles else file.cities.get(typed)
            if not city:
                close = [
                    key
                    for key in titles
                    if key[:1] == typed[:1]
                    and not key.startswith(typed)
                    # The files cut long names short, so only a long one may be the start.
                    and (len(key) > 15 or not typed.startswith(key))
                    and (_inside(typed, key) or _inside(key, typed))
                    and SequenceMatcher(None, typed, key).ratio() >= 0.7
                ]
                if len(close) == 1:
                    city = close[0]
                    notes.append(f"Read {where.city} as {titles[city]}.")
            if not city:
                near = get_close_matches(typed, titles, 3, 0.75)
                hint = f" Close names are {', '.join(titles[n] for n in near)}." if near else ""
                notes.append(f"No preparer gives an address in the city {where.city}.{hint}")
            longer = [t for k, t in titles.items() if city and k.startswith(city) and k != city]
            if longer:
                notes.append(
                    f"Longer city names are not included: {', '.join(sorted(longer)[:8])}."
                )
            tests.append(("city", lambda i: people[i].city_key == city))
        return tests

    @staticmethod
    def _fitting(
        file: _File, typed: str, notes: list[str]
    ) -> tuple[dict[int, int], dict[str, int], Callable[[int], bool]]:
        """The firms and the business names that fit, and who counts as working there.

        A firm fits like its best name, or 2 when less than one in twenty of its people give such a
        name. The others there do not count then.
        """
        words = _firm_words(typed)
        names = {
            name: fit
            for name in {person.business for person in file.people if person.business}
            if "".join(own := _firm_words(name)) not in _NO_NAME
            and (fit := _name_fit(name, own, words)) is not None
        }
        givers: defaultdict[int, list[int]] = defaultdict(list)
        for number, person in zip(file.firm_of, file.people, strict=True):
            if person.business in names:
                givers[number].append(names[person.business])
        fits = {
            number: min(found) if len(found) * 20 >= len(file.firms[number].rows) else 2
            for number, found in givers.items()
        }
        if not fits:
            known = {n[0]: n[1] for f in file.firms for n in f.names if n[2] > 1 or n is f.names[0]}
            near = get_close_matches("".join(words), known, 3, 0.8)
            hint = f" Close names are {', '.join(known[n] for n in near)}." if near else ""
            notes.append(f"No business name in this file fits {typed}.{hint}")

        def works_there(i: int) -> bool:
            tier = fits.get(file.firm_of[i])
            return tier is not None and (tier < 2 or file.people[i].business in names)

        return fits, names, works_there

    def _staff(self, file: _File, typed: str, notes: list[str]) -> _Test:
        """The test for people at the firm asked, with a note when most of a firm is left out."""
        fits, _, works_there = self._fitting(file, typed, notes)
        few = sorted((n for n in fits if fits[n] == 2), key=lambda n: -len(file.firms[n].rows))
        if few:
            firms = ", ".join(file.firms[n].names[0][1].rstrip(".") for n in few[:3])
            notes.append(
                f"Few people in these firms give the name {typed}, so the others there do not "
                f"count: {firms}."
            )
        return "firm", works_there

    def _preparers(self, file: _File, options: PreparerSearch) -> AdapterResult:
        people, notes = file.people, list[str]()

        def size(i: int) -> int:
            return len(file.firms[file.firm_of[i]].rows)

        tests = self._place(file, options, notes)
        if options.name:
            words = _person_words(options.name)
            tests.append(("name", lambda i: _is_person(people[i], words)))
        if options.firm:
            tests.append(self._staff(file, options.firm, notes))
        if options.website:
            tests.append(("website", lambda i: people[i].host == options.website))
        if options.phone:
            tests.append(("phone", lambda i: people[i].phone == options.phone))
        if options.credentials:
            wanted = set(options.credentials)
            tests.append(("credentials", lambda i: not wanted.isdisjoint(people[i].credentials)))
        if options.has_credential is not None:
            tests.append(
                ("has_credential", lambda i: bool(people[i].credentials) is options.has_credential)
            )
        if options.filing_season_program is not None:
            tests.append(
                (
                    "filing_season_program",
                    lambda i: people[i].season is options.filing_season_program,
                )
            )
        if options.has_phone is not None:
            tests.append(("has_phone", lambda i: bool(people[i].phone_text) is options.has_phone))
        if options.has_website is not None:
            tests.append(("has_website", lambda i: bool(people[i].website) is options.has_website))
        if options.min_firm_preparers or options.max_firm_preparers:
            low, high = options.min_firm_preparers or 1, options.max_firm_preparers or 100_000
            tests.append(("firm size", lambda i: low <= size(i) <= high))
        found, missed = _keep(range(len(people)), tests)
        if not found:
            notes += _why_empty(missed, "preparers", tests)
            if options.name:
                notes += self._last_names(file, _person_words(options.name))
        sign = {"last_name": 0, "largest_firm": -1, "smallest_firm": 1}[options.sort]
        found.sort(
            key=lambda i: (
                sign * size(i),
                file.firm_of[i] if sign else 0,
                _fold(people[i].last),
                _fold(people[i].first),
                i,
            )
        )
        shown = found[options.offset : options.offset + options.limit]
        rows = [self._person(file, i) for i in shown]
        items: list[Primitive] = [
            Person(
                id=f"{PROVIDER}:preparer:{file.slug}:{file.file_date}:{i + 1}",
                provider=PROVIDER,
                title=people[i].name,
                name=people[i].name,
                given_name=people[i].first or None,
                family_name=people[i].last or None,
                roles=["Tax preparer", *people[i].credentials],
                affiliations=[str(row["firm"])] if row["firm"] else [],
                summary=_line(row),
                url=_PAGE,
                attributes=row,
            )
            for i, row in zip(shown, rows, strict=True)
        ]
        firms = len({file.firm_of[i] for i in found})
        return self._result(
            file, options, "preparers", rows, items, len(found), notes, {"firms": firms}
        )

    @staticmethod
    def _last_names(file: _File, words: Sequence[str]) -> list[str]:
        names = {_joined(person.last): person.last for person in file.people}
        last = words[-1]
        if last in names:
            count = sum(_joined(person.last) == last for person in file.people)
            return [f"{count:,} people in this file have the last name {names[last]}."]
        near = get_close_matches(last, names, 3, 0.8)
        listed = f" Close last names are {', '.join(names[n] for n in near)}." if near else ""
        return [f"Nobody in this file has the last name {last}.{listed}"]

    def _person(self, file: _File, i: int) -> dict[str, JsonValue]:
        person, firm = file.people[i], file.firms[file.firm_of[i]]
        return {
            "name": person.name,
            "first_name": person.first or None,
            "middle_name": person.middle or None,
            "last_name": person.last or None,
            "suffix": person.suffix or None,
            "business_name": person.business,
            "credentials": list(person.credentials),
            "filing_season_program": person.season,
            **self._contact(file, person),
            "firm": firm.names[0][1] if firm.names else person.business,
            "firm_preparers": len(firm.rows),
        }

    @staticmethod
    def _contact(file: _File, person: _Preparer) -> dict[str, JsonValue]:
        boxed = bool(_PO_BOX.search(person.street or ""))
        shared = file.places[person.place] >= _FEW and not _APARTMENT.search(person.street or "")
        return {
            "phone": person.phone_text,
            "phone_may_be_personal": bool(person.phone_text) and file.phones[person.phone] < _FEW,
            "website": person.website,
            "domain": person.site or None,
            "street_address": person.street,
            "city": person.city or None,
            "state": None if person.state == "99" else person.state,
            "zip": person.zip or None,
            "country": person.country,
            "address_may_be_home": bool(person.street) and not boxed and not shared,
        }

    def _firms(self, file: _File, options: FirmSearch) -> AdapterResult:
        people, notes = file.people, list[str]()
        places = self._place(file, options, notes)
        area, apart = _keep(range(len(people)), places)
        if not area:
            notes += _why_empty(apart, "preparers", places)
        here: defaultdict[int, list[int]] = defaultdict(list)
        for i in area:
            here[file.firm_of[i]].append(i)
        tests: list[_Test] = []
        fits, names = dict[int, int](), dict[str, int]()
        if options.firm:
            fits, names, works_there = self._fitting(file, options.firm, notes)
            tests.append(("firm", lambda n: n in fits and any(map(works_there, here[n]))))

        def add(name: str, test: Callable[[_Preparer], bool], wanted: bool = True) -> None:
            tests.append((name, lambda n: any(test(people[i]) for i in here[n]) is wanted))

        if options.website:
            add("website", lambda p: p.host == options.website)
        if options.phone:
            add("phone", lambda p: p.phone == options.phone)
        wanted = set(options.credentials)
        if wanted:
            add("credentials", lambda p: not wanted.isdisjoint(p.credentials))
        if options.has_phone is not None:
            add("has_phone", lambda p: bool(p.phone_text), options.has_phone)
        if options.has_website is not None:
            add("has_website", lambda p: bool(p.website), options.has_website)
        if options.min_preparers or options.max_preparers:
            low, high = options.min_preparers or 1, options.max_preparers or 100_000
            tests.append(("size", lambda n: low <= len(here[n]) <= high))
        found, missed = _keep(here, tests)
        if not found and here:
            notes += _why_empty(missed, "firms", tests)
        rank = {
            n: sum(not wanted or not wanted.isdisjoint(people[i].credentials) for i in here[n])
            for n in found
        }
        labels = {n: self._firm_name(file, n, here[n]) for n in found}
        by_name = options.sort == "name"
        found.sort(
            key=lambda n: (
                fits.get(n, 0),
                0 if by_name else -rank[n],
                0 if by_name else -len(here[n]),
                _fold(labels[n][0]),
                n,
            )
        )
        shown = found[options.offset : options.offset + options.limit]
        rows, few = [], list[str]()
        for n in shown:
            named = [i for i in here[n] if people[i].business in names]
            # When few people there give the asked name, theirs is the contact to show.
            row = self._firm(file, n, here[n], labels[n], named if fits.get(n) == 2 else here[n])
            rows.append(row)
            if wanted:
                row["preparers_with_asked_credentials"] = rank[n]
            if options.firm:
                used = Counter(people[i].business or "" for i in file.firms[n].rows)
                row["matched_name"] = min(
                    (name for name in used if name in names), key=lambda x: (names[x], -used[x], x)
                )
                row["preparers_with_matched_name"] = len(named)
            if fits.get(n) == 2:
                few.append(
                    f"Only {len(named):,} of the {len(here[n]):,} preparers in the firm "
                    f"{labels[n][0]} give the name {str(row['matched_name']).rstrip('.')}. The "
                    "phone, website and address are theirs."
                )
        notes += few[:3]
        items: list[Primitive] = [
            Organization(
                id=f"{PROVIDER}:firm:{file.slug}:{file.file_date}:{file.firms[n].rows[0] + 1}",
                provider=PROVIDER,
                title=str(row["name"]),
                name=str(row["name"]),
                summary=f"Preparers: {row['preparers']:,}. {_line(row)}",
                website=cast("str | None", row["website"]),
                industry="Tax preparation",
                location=", ".join(str(row[k]) for k in ("city", "state") if row[k]) or None,
                url=_PAGE,
                identifiers={"domain": str(row["domain"])} if row["domain"] else {},
                attributes=row,
            )
            for n, row in zip(shown, rows, strict=True)
        ]
        extra: dict[str, JsonValue] = {
            "preparers": sum(len(here[n]) for n in found),
            "firms_with_one_preparer": sum(len(here[n]) == 1 for n in found),
        }
        return self._result(file, options, "firms", rows, items, len(found), notes, extra)

    @staticmethod
    def _firm_name(file: _File, number: int, here: Sequence[int]) -> tuple[str, str]:
        """The name most people in the area give the firm, and where the name comes from."""
        firm = file.firms[number]
        if firm.names:
            used = Counter[str]()
            if len(firm.names) > 1 and len(here) < len(firm.rows):
                used.update("".join(_firm_words(file.people[i].business or "")) for i in here)
            return max(firm.names, key=lambda name: used[name[0]])[1], "business name"
        first = file.people[firm.rows[0]]
        if len(firm.rows) == 1:
            return first.name, "preparer"
        if first.site:
            return first.site, "website"
        return f"Preparers at {first.phone_text}", "phone"

    def _firm(
        self,
        file: _File,
        number: int,
        here: Sequence[int],
        label: tuple[str, str],
        reach: Sequence[int],
    ) -> dict[str, JsonValue]:
        firm, everyone = file.firms[number], [file.people[i] for i in here]
        people = [file.people[i] for i in reach]
        phones = Counter(p.phone for p in people if p.phone)
        sites = Counter(p.site for p in people if p.site)
        places = Counter(p.place for p in people if p.place)
        cities = Counter(p.city for p in everyone if p.city)
        # The phone, website and address that most of its people give. Each may come from another.
        phone = next((p for p in people if phones and p.phone == phones.most_common(1)[0][0]), None)
        site = next((p for p in people if sites and p.site == sites.most_common(1)[0][0]), None)
        site = site or next((p for p in people if p.website), None)
        place = next((p for p in people if places and p.place == places.most_common(1)[0][0]), None)
        contact = self._contact(file, place or people[0])
        if phone:
            contact |= {k: v for k, v in self._contact(file, phone).items() if k[:5] == "phone"}
        if site:
            contact |= {"website": site.website, "domain": site.site or None}
        others: list[JsonValue] = [
            name[1]
            for name in firm.names
            if name[1] != label[0] and (name[2] > 1 or name is firm.names[0])
        ]
        return {
            "name": label[0],
            "name_from": label[1],
            "other_names": others[:5],
            "preparers": len(here),
            "preparers_in_file": len(firm.rows),
            "credentials": _tally(everyone),
            "no_credential": sum(not p.credentials for p in everyone),
            "filing_season_program": sum(p.season for p in everyone),
            **contact,
            "preparers_at_phone": phones[phone.phone] if phone else 0,
            "preparers_at_address": places[place.place] if place else 0,
            "city_count": len(cities),
            "cities": {city: count for city, count in cities.most_common(5)},
        }

    def _areas(self, file: _File, options: AreaRank) -> AdapterResult:
        people, notes = file.people, list[str]()
        tests = self._place(file, options, notes)
        if options.firm:
            tests.append(self._staff(file, options.firm, notes))
        wanted = set(options.credentials)
        if wanted:
            tests.append(("credentials", lambda i: not wanted.isdisjoint(people[i].credentials)))
        found, missed = _keep(range(len(people)), tests)
        if not found:
            notes += _why_empty(missed, "preparers", tests)
        groups: defaultdict[tuple[str, ...], list[int]] = defaultdict(list)
        for i in found:
            person = people[i]
            code = person.zip if file.slug == "international" else person.zip[:5]
            groups[
                (person.city if options.group_by == "city" else code, person.state, person.country)
            ].append(i)
        rows: list[dict[str, JsonValue]] = []
        for (area, state, country), members in groups.items():
            firms = Counter(file.firm_of[i] for i in members)
            here = [people[i] for i in members]
            rows.append(
                {
                    options.group_by: area or None,
                    "state": None if state == "99" else state,
                    "country": country,
                    "preparers": len(members),
                    "firms": len(firms),
                    "firms_with_one_preparer": sum(count == 1 for count in firms.values()),
                    "credentials": _tally(here),
                    "with_phone": sum(bool(p.phone_text) for p in here),
                    "with_website": sum(bool(p.website) for p in here),
                    "share_percent": round(100 * len(members) / len(found), 2),
                }
            )
            if options.group_by == "zip":
                rows[-1]["city"] = Counter(p.city for p in here).most_common(1)[0][0]
        return self._ranked(file, options, rows, len(found), notes)

    def _ranked(
        self,
        file: _File | None,
        options: AreaRank,
        rows: list[dict[str, JsonValue]],
        people: int,
        notes: list[str],
        extra: dict[str, JsonValue] | None = None,
    ) -> AdapterResult:
        by = options.group_by
        rows.sort(key=lambda row: (-cast(int, row[options.rank_by]), str(row[by])))
        shown = rows[options.offset : options.offset + options.limit]
        for number, row in enumerate(shown, options.offset + 1):
            row["rank"] = number
        items: list[Primitive] = [
            Observation(
                id=f"{PROVIDER}:{by}:{options.rank_by}:{row['country']}:{row['state']}:{row[by]}:"
                + "+".join([*options.credentials, options.firm or ""]),
                provider=PROVIDER,
                title=f"{row.get('state_name') or row[by]}: {row[options.rank_by]:,} "
                + ("tax preparers" if options.rank_by == "preparers" else "tax firms")
                + (f" with {' or '.join(options.credentials)}" if options.credentials else ""),
                url=_PAGE,
                metric=f"tax_{options.rank_by}",
                value=row[options.rank_by],
                unit=options.rank_by,
                dimensions={"group_by": by, "credentials": cast(JsonValue, options.credentials)},
                attributes=row,
            )
            for row in shown
        ]
        return self._result(
            file,
            options,
            "areas",
            shown,
            items,
            len(rows),
            notes,
            {"preparers": people, **(extra or {})},
        )

    async def _states(self, options: AreaRank) -> AdapterResult:
        slugs = sorted(set(_SLUGS.values()))

        async def one(slug: str) -> tuple[Counter[tuple[str, tuple[str, ...]]], str | None]:
            async def build() -> tuple[Counter[tuple[str, tuple[str, ...]]], str | None]:
                return await asyncio.to_thread(
                    _count, await self._read(slug), abroad=slug == "international"
                )

            return await self._counts.remember(slug, build)

        answers = await asyncio.gather(*map(one, slugs), return_exceptions=True)
        totals: defaultdict[str, Counter[tuple[str, ...]]] = defaultdict(Counter)
        days: set[str] = set()
        failed: list[str] = []
        for slug, answer in zip(slugs, answers, strict=True):
            if isinstance(answer, PergamonError):
                failed.append(slug)
            elif isinstance(answer, BaseException):
                raise answer
            else:
                # The IRS makes the international file on another day.
                days.update([answer[1]] if answer[1] and slug != "international" else [])
                for (state, held), number in answer[0].items():
                    totals[state][held] += number
        # Without any state file the international one alone would look like no preparers.
        if {*slugs} <= {*failed, "international"}:
            raise next(answer for answer in answers if isinstance(answer, PergamonError))
        if failed:
            note_unread(errors=[a for a in answers if isinstance(a, PergamonError)])
        notes = [f"The IRS did not return the files for {', '.join(failed)}."] if failed else []
        notes.append(
            f"Read from {len(slugs) - len(failed)} files on the IRS page. Counts are not adjusted "
            "for population. People whom the international file lists in Puerto Rico and other US "
            "territories count there. Other addresses abroad are left out."
        )
        wanted = set(options.credentials)
        rows: list[dict[str, JsonValue]] = []
        for state, sets in totals.items():
            kept = {
                held: n for held, n in sets.items() if not wanted or not wanted.isdisjoint(held)
            }
            by_credential = Counter[str]()
            for held, number in kept.items():
                by_credential.update(dict.fromkeys(held, number))
            if kept:
                rows.append(
                    {
                        "state": state,
                        "state_name": _STATE_NAMES.get(state, state),
                        "country": "US",
                        "preparers": sum(kept.values()),
                        "credentials": {k: v for k, v in by_credential.most_common()},
                        "all_preparers": sets.total(),
                    }
                )
        total = sum(cast(int, row["preparers"]) for row in rows)
        for row in rows:
            row["share_percent"] = round(100 * cast(int, row["preparers"]) / total, 2)
        dates: dict[str, JsonValue] = {"file_date": max(days, default=None)}
        if len(days) > 1:
            notes.append(f"The state files are dated {min(days)} to {max(days)}.")
        return self._ranked(None, options, rows, total, notes, dates)

    def _result(
        self,
        file: _File | None,
        options: _Search | AreaRank,
        kind: str,
        rows: Sequence[dict[str, JsonValue]],
        items: list[Primitive],
        total: int,
        notes: list[str],
        extra: dict[str, JsonValue],
    ) -> AdapterResult:
        if total and not rows:
            notes.append(f"offset is past the last of {total:,} {kind}.")
        if file:
            posted = f" and was posted on {file.posted}" if file.posted else ""
            notes.append(f"The file is dated {file.file_date or 'without a day'}{posted}.")
            if file.slug == "international":
                notes.append(_ABROAD_NOTE)
            extra |= {"file_date": file.file_date, "posted_date": file.posted}
        if kind != "areas" and rows:
            notes.append(_LABEL_NOTE)
        if file and rows:
            notes.append(_FIRM_NOTE)
        end = options.offset + len(rows)
        return AdapterResult(
            data={
                kind: cast(JsonValue, list(rows)),
                "count": len(rows),
                "total": total,
                "area": _STATE_NAMES[str(options.state)] if options.state else "All states",
                **extra,
                "note": " ".join([*notes, _BASE_NOTE]),
            },
            primitives=items,
            source_urls=[file.url if file else _PAGE, *([_PAGE] if file else [])],
            page=Page(total=total, next_cursor=str(end) if rows and end < total else None),
        )


def _line(row: dict[str, JsonValue]) -> str:
    """Credentials, place and phone on one line."""
    held = ", ".join(cast("Iterable[str]", row["credentials"])) or "no credential listed"
    place = ", ".join(str(row[key]) for key in ("city", "state") if row[key])
    return ". ".join(part for part in (held, place, cast("str | None", row["phone"])) if part)


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [TaxPreparersAdapter(settings, http)]
