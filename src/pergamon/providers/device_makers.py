"""Medical device makers and new device clearances, from the FDA's openFDA service.

The FDA keeps one listing record for each device a site makes, sterilizes, relabels or imports, so
one site can have hundreds. A count of the site numbers finds the sites, and a second read brings
their listings. openFDA counts at most 1,000 different values and skips at most 25,000 records.

Search text is always quoted. City text is matched whole in the USA, because the plain search for
Boston also finds South Boston. openFDA refuses an accent in a search but publishes some names with
one, so those names are found with a star in place of the letter.
"""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from difflib import get_close_matches
from functools import cache
from hashlib import sha256
from importlib import resources
from itertools import islice, product
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Filing, Observation, Organization, Primitive, Product
from pergamon.providers.base import SourceAdapter

_HOSTS = ("api.fda.gov",)
_BASE = "https://api.fda.gov/device"
_MOST_VALUES = 1_000
_MOST_ROWS = 1_000
_MOST_SKIP = 25_000
_TTL_SECONDS = 21_600
_LICENSE = (
    "U.S. government data. openFDA gives its terms at https://open.fda.gov/terms/ and its license "
    "at https://open.fda.gov/license/. Pergamon could not open those pages when this was built, "
    "so read them before you republish."
)
# The register files these under country US and a state code.
_TERRITORIES = {"puerto rico": "PR", "guam": "GU", "virgin islands": "VI"}
_STATES = {**US_STATES, **_TERRITORIES}
_NICKNAMES = {
    "nyc": "New York",
    "new york city": "New York",
    "la": "Los Angeles",
    "sf": "San Francisco",
    "philly": "Philadelphia",
}
# One city that makers abroad write in several ways.
_SAME_CITY = (
    ("bangalore", "bengaluru"),
    ("beijing", "peking"),
    ("cologne", "koln", "koeln"),
    ("copenhagen", "kobenhavn"),
    ("florence", "firenze"),
    ("geneva", "geneve"),
    ("gothenburg", "goteborg"),
    ("gurgaon", "gurugram"),
    ("milan", "milano"),
    ("mumbai", "bombay"),
    ("munich", "munchen", "muenchen"),
    ("nuremberg", "nurnberg", "nuernberg"),
    ("prague", "praha"),
    ("vienna", "wien"),
    ("zurich", "zuerich"),
)
# One word that addresses in the USA write in several ways.
_CITY_WORDS = {
    word: group
    for group in (
        ("north", "n"),
        ("south", "s"),
        ("east", "e"),
        ("west", "w"),
        ("beach", "bch"),
        ("center", "ctr", "centre"),
        ("cliffs", "clfs"),
        ("estates", "est", "ests"),
        ("fort", "ft"),
        ("gardens", "gdns"),
        ("heights", "hts", "hgts"),
        ("hills", "hls"),
        ("island", "is"),
        ("junction", "jct"),
        ("mount", "mt"),
        ("mountain", "mtn"),
        ("park", "pk"),
        ("saint", "st"),
        ("springs", "spgs", "spg"),
        ("square", "sq"),
        ("terrace", "ter"),
        ("township", "twp"),
        ("valley", "vly"),
        ("village", "vlg"),
    )
    for word in group
}
# A city such as Port Washington or West New York does not end with its state.
_CITY_STARTS = frozenset({*_CITY_WORDS, "lake", "new", "old", "port"})
_LEGAL = frozenset(
    "ab ag bv co company corp corporation gmbh inc incorporated kg limited llc llp lp ltd nv plc "
    "sa sarl spa srl".split()
)
_SHORT = {
    "ft": "fort",
    "intl": "international",
    "mfg": "manufacturing",
    "mt": "mount",
    "st": "saint",
}
_SWAPS = {**_SHORT, **{long: short for short, long in _SHORT.items()}}
_JOINERS = frozenset({"&", "and"})
_PLAIN_WORDS = frozenset(
    "a an and device devices equipment for in of or product products supplies the to with".split()
)
# Words that people add and the FDA mostly leaves out, such as x ray machine.
_VAGUE_WORDS = frozenset(
    "apparatus instrument instruments machine machines system systems tool tools unit units".split()
)
_LETTERS = str.maketrans(
    {
        "\u2019": "'",
        "\u00d8": "O",
        "\u00f8": "o",
        "\u00df": "ss",
        "\u0142": "l",
        "\u0141": "L",
        "\u00e6": "ae",
        "\u00c6": "Ae",
        "\u0153": "oe",
        "\u0131": "i",
        "\u2122": " ",
        "\u00ae": " ",
    }
)
# The other plain spelling of these letters, such as Duerr for D\u00fcrr.
_LONG_LETTERS = str.maketrans(
    {"\u00e4": "ae", "\u00f6": "oe", "\u00f8": "oe", "\u00fc": "ue", "\u00e5": "aa"}
)
# Some records hold Windows signs such as the trademark sign as control codes.
_WINDOWS = {code: bytes([code]).decode("cp1252", "ignore") for code in range(0x80, 0xA0)}

Activity = Literal[
    "manufacture",
    "contract_manufacture",
    "sterilize",
    "relabel",
    "import",
    "design_only",
    "remanufacture",
    "reprocess",
    "export_to_us",
    "private_label",
    "export_only",
    "complaint_files",
]
_ACTIVITIES: dict[str, str] = {
    "manufacture": "Manufacture Medical Device",
    "contract_manufacture": (
        "Manufacture Medical Device for Another Party (Contract Manufacturer)"
    ),
    "sterilize": "Sterilize Medical Device for Another Party (Contract Sterilizer)",
    "relabel": "Repack or Relabel Medical Device",
    "design_only": "Develop Specifications But Do Not Manufacture At This Facility",
    "remanufacture": "Remanufacture Medical Device",
    "reprocess": "Reprocess Single-Use Device",
    "export_to_us": "Export Device to the United States But Perform No Other Operation on Device",
    "private_label": "Foreign Private Label Distributor",
    "export_only": "Manufacture Device in the United States for Export Only",
    "complaint_files": "Complaint File Establishment per 21 CFR 820.198",
}
Specialty = Literal[
    "Anesthesiology",
    "Cardiovascular",
    "Clinical Chemistry",
    "Clinical Toxicology",
    "Dental",
    "Ear, Nose, Throat",
    "Gastroenterology, Urology",
    "General Hospital",
    "General, Plastic Surgery",
    "Hematology",
    "Immunology",
    "Medical Genetics",
    "Microbiology",
    "Neurology",
    "Obstetrics/Gynecology",
    "Ophthalmic",
    "Orthopedic",
    "Pathology",
    "Physical Medicine",
    "Radiology",
]
_STATUS = {"1": "Active", "5": "Active, still waiting for a registration number"}
_DECISIONS = {
    "APPR": "Approved",
    "APWD": "Approval later withdrawn",
    "APRL": "Reclassified after approval",
    "APCV": "Converted",
    "DENY": "Denied",
}
_UNLABELED_NOTE = (
    "decision is blank when this source gives no meaning for the code. The FDA puts code OK30 on "
    "30-day notices."
)
_LISTING_NOTE = (
    "Registration and listing do not mean that the FDA approved or inspected the site or its "
    "products. The makers file this information themselves."
)
_PERSON_NOTE = (
    "official_correspondent and us_agent may name a person with a direct phone or email. The FDA "
    "leaves the correspondent blank on many records. Only sites outside the USA have a US agent."
)
_DECISION_NOTE = "The company address is the one on the application, not always a factory."


@dataclass(frozen=True, slots=True)
class _Place:
    """One way to read the city text with its state or country."""

    city: str
    state: str | None
    country: str | None
    note: str | None = None


@dataclass(frozen=True, slots=True)
class _Table:
    """One openFDA table and the fields that hold the same fact in it."""

    path: str
    company: tuple[str, ...]
    product: tuple[str, ...]
    brand: str | None
    city: str
    state: str
    country: str | None
    zip: str
    specialty: str
    device_class: str
    product_code: str
    date: str


_LISTINGS = _Table(
    path="registrationlisting",
    company=("registration.name", "registration.owner_operator.firm_name"),
    product=("products.openfda.device_name",),
    brand="proprietary_name",
    city="registration.city",
    state="registration.state_code",
    country="registration.iso_country_code",
    zip="registration.zip_code",
    specialty="products.openfda.medical_specialty_description",
    device_class="products.openfda.device_class",
    product_code="products.product_code",
    date="products.created_date",
)
_CLEARED = _Table(
    path="510k",
    company=("applicant",),
    product=("device_name", "openfda.device_name"),
    brand=None,
    city="city",
    state="state",
    country="country_code",
    zip="zip_code",
    specialty="advisory_committee_description",
    device_class="openfda.device_class",
    product_code="product_code",
    date="decision_date",
)
_APPROVED = _Table(
    path="pma",
    company=("applicant",),
    product=("trade_name", "generic_name", "openfda.device_name"),
    brand=None,
    city="city",
    state="state",
    country=None,
    zip="zip",
    specialty="advisory_committee_description",
    device_class="openfda.device_class",
    product_code="product_code",
    date="decision_date",
)
_Answer = tuple[dict[str, JsonValue], list[Primitive], Page]
_SITE = "registration.registration_number"
_OWNER = "registration.owner_operator.owner_operator_number"
_WAITING = "registration.status_code:5"


class _Filters(BaseModel, extra="forbid", str_strip_whitespace=True):
    company: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Company name, such as Boston Scientific, C.R. Bard or Smith and Nephew.",
    )
    product: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Device type or brand, such as surgical mask, wheelchair, hearing aid or Tegaderm. "
            "Every word must be there. The FDA has its own names for device types."
        ),
    )
    product_code: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z]{3}$",
        description="FDA three letter product code, such as FXX for surgical masks.",
    )
    specialty: Specialty | None = Field(default=None, description="FDA medical specialty.")
    device_class: Literal[1, 2, 3] | None = Field(
        default=None, description="FDA risk class. 1 is the lowest risk and 3 is the highest."
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description=(
            "City, such as Austin, Austin, TX, Berlin, Germany or Shenzhen. Outside the USA a "
            "province such as Guangdong often works too."
        ),
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="US state or Puerto Rico, as a name or two letters.",
    )
    zip: str | None = Field(
        default=None, pattern=r"^\d{3,5}$", description="US ZIP code, or its first 3 or 4 digits."
    )
    since: date | None = Field(
        default=None,
        description=(
            "On or after this date, such as 2026-10-01. For listings this is the date a device "
            "on the listing was listed. For clearances and approvals it is the decision date."
        ),
    )
    until: date | None = Field(default=None, description="On or before this date.")

    @field_validator("state")
    @classmethod
    def _known_state(cls, value: str | None) -> str | None:
        code = _state(value) if value else None
        if value and not code:
            raise ValueError("Use a US state such as Texas or TX. Use city or country elsewhere")
        return code

    @field_validator("product_code")
    @classmethod
    def _upper(cls, value: str | None) -> str | None:
        return value.upper() if value else None

    @model_validator(mode="after")
    def _dates_in_order(self) -> _Filters:
        if self.since and self.until and self.since > self.until:
            raise ValueError("since is later than until")
        return self


class _CountryFilters(_Filters):
    country: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="Country, as a name or two letters, such as Germany, DE or USA.",
    )

    @field_validator("country")
    @classmethod
    def _known_country(cls, value: str | None) -> str | None:
        code = _country(value) if value else None
        if value and not code:
            names = {name.casefold(): name for name in _countries()[0].values()}
            close = get_close_matches(value.casefold(), names, 1, 0.75)
            hint = f" such as {names[close[0]]}" if close else " or its two letter code"
            raise ValueError(f"Use an English country name{hint}")
        return code

    @model_validator(mode="after")
    def _state_is_american(self) -> _CountryFilters:
        if self.country in _TERRITORIES.values() and self.state in (None, self.country):
            self.state, self.country = self.country, "US"
        if self.state and self.country not in (None, "US"):
            raise ValueError("state is for the USA only. Use city for a province elsewhere")
        if self.zip and self.country not in (None, "US"):
            raise ValueError("zip is for the USA only. Use city elsewhere")
        return self


class _ListingFilters(_CountryFilters):
    activity: Activity | None = Field(
        default=None,
        description=(
            "What the site does with devices. sterilize and contract_manufacture are services for "
            "other companies. import means the site is an initial importer. design_only means the "
            "company designs a device that others make."
        ),
    )
    registration_number: str | None = Field(
        default=None,
        pattern=r"^\d{5,12}$",
        description="FDA registration number of one site, from establishments.search.",
    )
    clearance_number: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z]{1,3}\d{4,8}$",
        description=(
            "Clearance or approval number of a device, such as K143375 or P980033, to see which "
            "sites list it."
        ),
    )


class EstablishmentSearch(_ListingFilters):
    waiting: bool = Field(
        default=False,
        description=(
            "true for sites that still wait for a registration number. Most are new to the "
            "register. limit and offset then count owners, who may have several sites."
        ),
    )
    limit: int = Field(default=10, ge=1, le=25, description="How many sites to return.")
    offset: int = Field(default=0, ge=0, le=999, description="How many sites to skip.")


class ProductSearch(_ListingFilters):
    limit: int = Field(default=10, ge=1, le=100, description="How many listings to return.")
    offset: int = Field(
        default=0, ge=0, le=_MOST_SKIP, description="How many listings to skip, up to 25,000."
    )


class ListingRank(_ListingFilters):
    group_by: Literal["device_type", "specialty", "state", "country", "activity"] = Field(
        default="device_type", description="What to count the makers by."
    )
    limit: int = Field(default=10, ge=1, le=25, description="How many groups to return.")
    offset: int = Field(default=0, ge=0, le=999, description="How many groups to skip.")


class ClearanceSearch(_CountryFilters):
    clearance_number: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z]{1,3}\d{4,8}$",
        description="One clearance number, such as K262796.",
    )
    de_novo: bool = Field(
        default=False,
        description="true for De Novo decisions only, which open a new type of device.",
    )
    limit: int = Field(default=10, ge=1, le=100, description="How many clearances to return.")
    offset: int = Field(
        default=0, ge=0, le=_MOST_SKIP, description="How many clearances to skip, up to 25,000."
    )


class ApprovalSearch(_Filters):
    pma_number: str | None = Field(
        default=None, pattern=r"^[A-Za-z]{1,2}\d{4,8}$", description="One PMA number."
    )
    include_changes: bool = Field(
        default=False,
        description=(
            "true to add supplements, which are changes to a device approved before, such as a "
            "new factory, design or label."
        ),
    )
    limit: int = Field(default=10, ge=1, le=100, description="How many approvals to return.")
    offset: int = Field(
        default=0, ge=0, le=_MOST_SKIP, description="How many approvals to skip, up to 25,000."
    )


@cache
def _countries() -> tuple[dict[str, str], dict[str, str]]:
    path = resources.files("pergamon.data").joinpath("device_makers_countries.json")
    held = json.loads(path.read_text(encoding="utf-8"))
    codes = {_plain(name): code for code, name in held["names"].items()}
    return held["names"], {**codes, **held["aliases"]}


def _fold(text: str) -> str:
    """The text in plain ASCII letters. openFDA refuses a search with an accent."""
    split = unicodedata.normalize("NFKD", text.translate(_LETTERS))
    return split.encode("ascii", "ignore").decode()


def _plain(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", _fold(text).casefold()))


def _state(text: str) -> str | None:
    code = re.sub(r"[.\s]", "", text).upper()  # D.C.
    return code if code in _STATES.values() else _STATES.get(_plain(text))


def _country(text: str) -> str | None:
    names, codes = _countries()
    code = text.strip().upper()
    return code if code in names else codes.get(_plain(text))


def _abroad(text: str) -> str | None:
    """The country in this text. Puerto Rico counts as a state here."""
    code = _country(text)
    return None if code in _TERRITORIES.values() else code


def _words(text: str, endings: frozenset[str] = _LEGAL) -> list[str]:
    """The words of a name without its legal ending. C.R. and C R become cr."""
    joined = re.sub(r"\b([a-z])\.?\s*(?=[a-z]\b)", r"\1", _fold(text).casefold())
    words = re.findall(r"[a-z0-9]+(?:'[a-z0-9]+)*|&", joined)
    while len(words) > 1 and words[0] == "the":
        words.pop(0)
    while len(words) > 1 and (words[-1] in endings or words[-1] in _JOINERS):
        words.pop()
    return words


def _core(text: str) -> list[str]:
    """The words of a name without and."""
    words = _words(text)
    return [word for word in words if word not in _JOINERS] or words


def _phrases(text: str) -> list[str]:
    """The ways a publisher may spell a company name, each as one run of words."""
    typed, words = _words(text), _core(text)
    found = [words, ["and" if word == "&" else word for word in typed], _core(_long(text))]
    found += [[*words[:i], words[i] + words[i + 1], *words[i + 2 :]] for i in range(len(words) - 1)]
    found.append(_words(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", _fold(text))))  # MediTech
    for i, word in enumerate(words):
        others = [_SWAPS[word]] if word in _SWAPS else []
        if word.isalpha() and len(word) in (2, 3):
            others += [".".join(word), " ".join(word)]  # CR Bard, C.R. Bard and C R Bard
        if "'" in word:
            others += [word.replace("'", ""), word.replace("'", " ")]
        elif len(word) > 4:
            others.append(f"{word.removesuffix('s')}'s")
        found += [[*words[:i], other, *words[i + 1 :]] for other in others]
    return list(dict.fromkeys(" ".join(run) for run in found if run))[:30]


def _without_s(text: str) -> list[str]:
    """The name with one word at a time in its form without s."""
    words = _core(text)
    return [
        " ".join([*words[:i], re.sub("'?s$", "", word), *words[i + 1 :]])
        for i, word in enumerate(words)
        if len(word) > 4 and word.endswith("s") and not word.endswith("ss")
    ]


def _city_phrases(text: str) -> list[str]:
    """The ways an address may spell a city, such as S Plainfield for South Plainfield."""
    found: list[str] = []
    for words in (_words(text, frozenset()), _words(_long(text), frozenset())):
        spelled = [
            (*_CITY_WORDS.get(word, (word,)), word.replace("'", " "), word.replace("'", ""))
            for word in words
        ]
        found += [" ".join(run) for run in islice(product(*map(dict.fromkeys, spelled)), 60)]
        found += [
            " ".join([*words[:i], words[i] + words[i + 1], *words[i + 2 :]])
            for i in range(len(words) - 1)
        ]
        found.append(re.sub(r"\bmc(?=[a-z])", "mc ", " ".join(words)))  # Mc Lean
    return list(dict.fromkeys(filter(None, found)))


def _long(text: str) -> str:
    return unicodedata.normalize("NFC", text.casefold()).translate(_LONG_LETTERS)


def _short(text: str) -> str:
    """The plain text with ae, oe and ue as one letter, so Boeblingen is Boblingen."""
    return re.sub(r"(?<=[aou])e", "", _plain(text).replace("aa", "a"))


def _starred(text: str) -> str:
    """A search that finds the words of a name with accents. It is blank when it is too loose."""
    typed = unicodedata.normalize("NFC", text.casefold())
    words = re.findall(r"\w+", typed)
    words = [word for word in words if _plain(word) not in _LEGAL | _JOINERS] or words
    hidden = r"[aeiouyc]+" if typed.isascii() else r"[^\x00-\x7f]+"
    stars = [star for word in words if (star := re.sub(hidden, "*", word)) != "*"]
    if len("".join(stars).replace("*", "")) < (3 if typed.isascii() else 1):
        return ""
    return f"({' AND '.join(stars)})"


def _holds(forms: set[str], phrases: set[str]) -> bool:
    return any(f" {phrase} " in f" {form} " for form in forms for phrase in phrases)


def _published(field: str, names: Iterable[str], seen: Iterable[str]) -> str:
    """The search for these published names and no other name that was seen."""
    kept = list(dict.fromkeys(names))
    clauses = [f"{field}:{_quoted(plain)}"] if (plain := [n for n in kept if n.isascii()]) else []
    accented = [name for name in kept if not name.isascii()]
    if accented:
        masks = [
            "".join(
                "*" if not sign.isascii() else sign if sign.isalnum() else f"\\{sign}"
                for sign in name
            )
            for name in accented
        ]
        clause = f"{field}:({' OR '.join(masks)})"
        looks = "|".join(
            ".*".join(map(re.escape, re.split(r"[^\x00-\x7f]", name))) for name in accented
        )
        wrong = [
            name
            for name in seen
            if name.isascii() and name not in kept and re.fullmatch(looks, name)
        ]
        clauses.append(f"({clause} AND NOT {field}:{_quoted(wrong)})" if wrong else clause)
    return " OR ".join(clauses)


def _numbers(word: str) -> list[str]:
    """One mask, two masks. One lens, two lenses. One battery, two batteries."""
    forms = [word, f"{word}s", f"{word}es"]
    if word.endswith("s") and len(word) > 3:
        forms.append(word[:-1])
    if word.endswith("es") and len(word) > 4:
        forms.append(word[:-2])
    if word.endswith("ies"):
        forms.append(f"{word[:-3]}y")
    if word.endswith("y"):
        forms.append(f"{word[:-1]}ies")
    if word.endswith(("sis", "ses")):  # one prosthesis, two prostheses
        forms.append(f"{word[:-2]}{'es' if word.endswith('sis') else 'is'}")
    if word in ("xray", "xrays"):
        forms.append("x ray")
    return forms


def _device_words(words: list[str]) -> str:
    """Every word, or the words with two neighbors joined, such as wheel chair and wheelchair."""
    ways = [words]
    ways += [[*words[:i], words[i] + words[i + 1], *words[i + 2 :]] for i in range(len(words) - 1)]
    return (
        "("
        + " OR ".join(
            "(" + " AND ".join(_quoted(_numbers(word)) for word in way) + ")" for way in ways
        )
        + ")"
    )


def _quoted(values: Iterable[str]) -> str:
    safe = (value.replace("\\", "\\\\").replace('"', '\\"') for value in values)
    return "(" + " OR ".join(f'"{value}"' for value in safe) + ")"


def _either(fields: Iterable[str], value: str) -> str:
    return " OR ".join(f"{field}:{value}" for field in fields)


def _joined(clauses: Iterable[str]) -> str:
    return " AND ".join(f"({clause})" for clause in clauses)


def _in_country(table: _Table, country: str) -> str:
    """Addresses in this country. Without a country column a US state is the only sign."""
    if table.country:
        return f'{table.country}:"{country}"'
    return f"{'' if country == 'US' else 'NOT '}{table.state}:[AA TO ZZ]"


def _in_state(table: _Table, state: str) -> str:
    clause = f'{table.state}:"{state}" AND {_in_country(table, "US")}'
    if table.country and state in _TERRITORIES.values():
        return f"({clause}) OR {_in_country(table, state)}"
    return clause


def _borders(
    reader: _Reader, table: _Table, state: str | None, country: str | None
) -> dict[str, str]:
    if state:
        return {"state": _in_state(table, state)}
    if not country:
        return {}
    if not table.country and country != "US":
        reader.notes.append(
            f"This table has no country, so {_countries()[0][country]} only leaves out addresses "
            "in the USA."
        )
    return {"country": _in_country(table, country)}


def _places(options: _Filters, notes: list[str]) -> list[_Place]:
    """The ways to read the city text with its state or country, the likeliest first."""
    city, *parts = (part.strip() for part in (options.city or "").split(","))
    fixed = cast("str | None", getattr(options, "country", None))
    fixed = "US" if options.state else fixed
    known = [(part, _state(part), _abroad(part)) for part in parts if part]
    countries = [country for _, state, country in known if country and not state]
    states = [state for _, state, _ in known if state]
    for part, state, country in known:
        if (state and options.state not in (None, state)) or (
            country and not state and fixed not in (None, country)
        ):
            raise InvalidOptions(f"The city says {part}, but another filter disagrees")
    country = fixed or (countries[-1] if countries else None)
    notes += [
        f"{part} is not a state or country, so it was not used."
        for part, held, abroad in known
        if not held and not abroad
    ]
    if known and country not in (None, "US"):
        notes += [
            f"{part} was read as a province, so it was not used."
            for part, state, abroad in known
            if state and abroad != country
        ]
        return [_Place(city, None, country)]
    state = options.state or (states[0] if states else None)
    found = [_Place(city, state, "US" if state else country)]
    if state and not fixed and not countries:
        found += [
            _read_as(city, part, state, abroad) for part, held, abroad in known if held and abroad
        ]
    words = city.split()
    if known:
        return found
    tails = []
    for size in range(min(3, len(words) - 1), 0, -1):
        head, tail = " ".join(words[:-size]), " ".join(words[-size:])
        if head.casefold() in _CITY_STARTS and len(tail) > 2:
            continue
        held, abroad = _state(tail), _abroad(tail)
        if held and options.state in (None, held) and country in (None, "US"):
            tails.append(_Place(head, held, "US"))
        if abroad and fixed in (None, abroad) and not options.state:
            read = held and not fixed
            tails.append(_read_as(head, tail, held, abroad) if read else _Place(head, None, abroad))
    return tails + found


def _read_as(city: str, part: str, state: str | None, country: str) -> _Place:
    name = _countries()[0][country]
    note = f"No address is in {city}, {state}, so {part} was read as the country {name}."
    return _Place(city, None, country, note)


def _text(value: Any) -> str | None:
    """Published text with its spaces tidied. Blanks and dashes become null."""
    text = " ".join(str(value or "").translate(_WINDOWS).split()).replace(" ,", ",")
    return text if text.strip("- ") else None


def _join(*parts: Any) -> str | None:
    return " ".join(text for part in parts if (text := _text(part))) or None


def _phone(text: str | None) -> str | None:
    """x-401-4138783-x holds a country code, an area code, a number and an extension."""
    parts = [part if part.strip("xX ") else "" for part in (text or "").split("-", 3)]
    home, area, number, extension = [*parts, "", "", "", ""][:4]
    home = home.lstrip("0")
    if not number:
        return area or None
    if home in ("", "1") and len(area) == 3 and len(number) == 7:
        phone = f"{area}-{number[:3]}-{number[3:]}"
    else:
        phone = " ".join(part for part in (f"+{home}" if home else "", area, number) if part)
    return f"{phone} ext. {extension}" if extension else phone


def _day(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=UTC)
    except ValueError:
        return None


def _objects(value: Any) -> list[dict[str, Any]]:
    return [item for item in value or [] if isinstance(item, dict)]


class _Reader:
    """The requests of one call, with their addresses, the data date and the notes."""

    def __init__(self, http: HttpGateway, key: str | None) -> None:
        self._http = http
        self._key = key
        self.urls: list[str] = []
        self.as_of: str | None = None
        self.notes: list[str] = []

    async def _get(self, table: _Table, search: str, **more: str | int) -> dict[str, Any]:
        """One openFDA reply. It answers 404 when nothing fits, which is an empty reply here."""
        params: dict[str, str | int | float | bool | None] = {**more}
        if search:
            params["search"] = search
        if self._key:
            params["api_key"] = self._key
        reply = await self._http.get(
            f"{_BASE}/{table.path}.json", allowed_hosts=_HOSTS, params=params
        )
        if reply.status_code == 429:
            raise UpstreamRateLimited(
                "openFDA has no requests left for this address right now. Wait, or set a free "
                "PERGAMON_OPENFDA_API_KEY for a higher daily limit",
                upstream_status=429,
            )
        empty = reply.status_code == 404 and '"NOT_FOUND"' in reply.text
        if not empty:
            ensure_success(reply, provider="fda-device-registrations")
        payload = reply.json()
        if not isinstance(payload, dict) or not (empty or isinstance(payload.get("results"), list)):
            raise UpstreamError("openFDA returned a reply without results")
        self.urls.append(reply.source_url("api_key"))
        if empty:
            return {"results": [], "meta": {}}
        self.as_of = cast("dict[str, Any]", payload["meta"]).get("last_updated") or self.as_of
        return payload

    async def rows(
        self, table: _Table, search: str, limit: int, skip: int = 0, sort: str = ""
    ) -> tuple[list[dict[str, Any]], int]:
        more: dict[str, str | int] = {"limit": limit, "skip": skip}
        if sort:
            more["sort"] = sort
        reply = await self._get(table, search, **more)
        total = reply["meta"].get("results", {}).get("total", 0)
        return _objects(reply["results"]), int(total)

    async def with_accents(
        self, table: _Table, field: str, texts: Iterable[str], where: str = ""
    ) -> list[str]:
        """Published names that may be these texts with accents."""
        stars = " OR ".join(filter(None, map(_starred, texts)))
        if not stars:
            return []
        return list(await self.count(table, f"{field}:({stars}){where}", f"{field}.exact"))

    async def total(self, table: _Table, search: str) -> int:
        return (await self.rows(table, search, 1))[1]

    async def count(self, table: _Table, search: str, field: str) -> dict[str, int]:
        """How many records hold each value, most first. At most 1,000 values come back."""
        reply = await self._get(table, search, count=field, limit=_MOST_VALUES)
        return {str(row["term"]): int(row["count"]) for row in _objects(reply["results"])}


class DeviceMakersAdapter(SourceAdapter):
    provider_id = "fda-device-registrations"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._key = settings.openfda_api_key
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="FDA Medical Device Makers and Clearances",
            description=(
                "Companies registered with the FDA to make, contract manufacture, sterilize, "
                "import or relabel medical devices, with contacts, and the devices they list. "
                "Also new 510(k) and De Novo clearances and PMA approvals. "
                "No key is needed. A free key raises the daily limit."
            ),
            homepage="https://open.fda.gov/apis/device/",
            license=_LICENSE,
            attribution="U.S. Food and Drug Administration, openFDA",
            capabilities=(
                CapabilityDescriptor(
                    id="establishments.search",
                    summary=(
                        "Which companies make, contract manufacture, sterilize, import or relabel "
                        "medical devices in a state, city or country, and who is their contact?"
                    ),
                    input_model=EstablishmentSearch,
                ),
                CapabilityDescriptor(
                    id="products.search",
                    summary=(
                        "What products does a medical device maker list with the FDA, and who "
                        "makes a device such as surgical masks?"
                    ),
                    input_model=ProductSearch,
                ),
                CapabilityDescriptor(
                    id="listings.rank",
                    summary=(
                        "Which medical device types, specialties, states or countries have the "
                        "most listings, and how many makers does each have?"
                    ),
                    input_model=ListingRank,
                ),
                CapabilityDescriptor(
                    id="clearances.search",
                    summary=(
                        "Which companies just got a medical device cleared by the FDA, and who "
                        "is the contact on the 510(k)?"
                    ),
                    input_model=ClearanceSearch,
                ),
                CapabilityDescriptor(
                    id="approvals.search",
                    summary=(
                        "Which companies just got FDA premarket approval (PMA) for a high risk "
                        "medical device?"
                    ),
                    input_model=ApprovalSearch,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {capability.id for capability in self.descriptor.capabilities}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        reader = _Reader(self._http, self._key)
        run = cast(
            "Callable[[_Reader, BaseModel], Awaitable[_Answer]]",
            {
                "establishments.search": self._establishments,
                "products.search": self._products,
                "listings.rank": self._rank,
                "clearances.search": self._clearances,
                "approvals.search": self._approvals,
            }[capability_id],
        )
        data, items, page = await run(reader, options)
        return AdapterResult(
            data={**data, "as_of": reader.as_of, "note": " ".join(dict.fromkeys(reader.notes))},
            primitives=items,
            source_urls=list(dict.fromkeys(reader.urls)),
            page=page,
            cache_ttl_seconds=_TTL_SECONDS,
        )

    # Filters

    async def _alike(
        self, reader: _Reader, table: _Table, field: str, typed: str
    ) -> tuple[str | None, list[str]]:
        """The search for names with the same letters as the typed one, and names close to it."""
        word = _core(typed)[0].replace("'", "")
        start = f"{word[:4]}*"
        if len(word) > 3:
            start = f"({word[:4]}* OR ({word[0]} AND {word[1:4]}*))"  # BBraun and B. Braun
        names = await reader.count(table, f"{field}:{start}", f"{field}.exact")
        wanted = "".join(_core(typed)).replace("'", "")
        keys = {name: "".join(_core(name)).replace("'", "") for name in names}
        same = [name for name, key in keys.items() if len(wanted) > 4 and key.startswith(wanted)]
        if same:
            return _published(f"{field}.exact", same[:50], names), same
        starts = {key[: len(wanted)]: name for name, key in reversed(keys.items())}
        return None, [starts[key] for key in get_close_matches(wanted, starts, 3, 0.8)]

    async def _company(self, reader: _Reader, table: _Table, typed: str) -> str | None:
        """The search for a company name, first as typed, then looser."""
        if not _plain(typed):
            raise InvalidOptions("company needs letters or digits from the Latin alphabet")
        phrases = _phrases(typed)
        exact = _either(table.company, _quoted(phrases))
        field, wanted = table.company[0], {_plain(phrase) for phrase in phrases}
        seen = await reader.with_accents(table, field, [typed])
        fits = [n for n in seen if _holds({_plain(n), _plain(_long(n))}, wanted)]
        if accented := [name for name in fits if not name.isascii()]:
            exact += f" OR {_published(f'{field}.exact', accented[:50], seen)}"
        near = [n for n in seen if n not in fits and _holds({_short(n)}, set(map(_short, phrases)))]
        if near:
            reader.notes.append(f"Names left out that may be the same are {', '.join(near[:3])}.")
        if await reader.total(table, exact):
            return exact
        words = _core(typed)
        if single := _without_s(typed):
            loose = _either(table.company, _quoted(single))
            if await reader.total(table, loose):
                reader.notes.append(f"No name has {typed}. These have {' or '.join(single)}.")
                return loose
        if len(words) > 1:
            loose = _either(table.company, "(" + " AND ".join(f'"{word}"' for word in words) + ")")
            if await reader.total(table, loose):
                reader.notes.append(f"No name has {typed} in one piece. These hold all its words.")
                return loose
        same, close = await self._alike(reader, table, table.company[0], typed)
        if same:
            reader.notes.append(f"Read {typed} as {', '.join(close[:3])}.")
            return same
        hint = f" Names close to it are {', '.join(close)}." if close else ""
        reader.notes.append(f"No company name in this table fits {typed}.{hint}")
        return None

    async def _city(self, reader: _Reader, table: _Table, place: _Place) -> tuple[str, str]:
        """The search for a city, and the published names when none is just this city."""
        name = _NICKNAMES.get(_plain(place.city), place.city)
        same = next((same for same in _SAME_CITY if _plain(name) in same), ())
        phrases = list(dict.fromkeys([*_city_phrases(name), *same]))
        search = f"{table.city}:{_quoted(phrases)}"
        where = ""
        if place.state:
            where = f" AND ({_in_state(table, place.state)})"
        elif place.country:
            where = f" AND ({_in_country(table, place.country)})"
        names, seen = await asyncio.gather(
            reader.count(table, f"{search}{where}", f"{table.city}.exact"),
            reader.with_accents(table, table.city, same or [name], where),
        )
        keys, wanted = {_short(phrase) for phrase in phrases}, {_plain(p) for p in phrases}
        other = [
            held
            for held in seen
            if _holds({_short(held)}, keys)
            and not (held.isascii() and _holds({_plain(held)}, wanted))
        ]
        whole = [held for held in names if " ".join(_words(held, frozenset())) in phrases]
        whole += [held for held in other if _short(held) in keys]
        exact = _published(f"{table.city}.exact", whole, seen)
        if whole and place.country == "US":
            return exact, ""
        # Outside the USA the city text often ends with the province.
        article = "the " if whole and _plain(name).startswith("the ") else ""
        loose = [f"{table.city}:{_quoted(f'{article}{p}' for p in phrases)}"] if names else []
        loose += [_published(f"{table.city}.exact", other[:50], seen)] if other else []
        if whole:
            return f"{exact} OR (({' OR '.join(loose)}) AND NOT ({_in_country(table, 'US')}))", ""
        spelled = list({_plain(held): held for held in [*names, *other]}.values())
        return " OR ".join(loose), ", ".join(spelled[:5])

    async def _place(self, reader: _Reader, table: _Table, options: _Filters) -> dict[str, str]:
        """The searches for the city with its state or country. Empty when no address fits."""
        places = _places(options, reader.notes)
        half: tuple[_Place, str, str] | None = None
        for place in places:
            if not _words(place.city, frozenset()):
                raise InvalidOptions("city needs letters from the Latin alphabet")
            search, names = await self._city(reader, table, place)
            if not search:
                continue
            if not names or not half:
                half = place, search, names
            if not names or place.country not in (None, "US"):
                break
        if half:
            place, search, names = half
            if place.note:
                reader.notes.append(place.note)
            if names:
                reader.notes.append(f"Read the city {place.city} as {names}.")
            return {**_borders(reader, table, place.state, place.country), "city": search}
        place = next((place for place in places if place.state), places[-1])
        area = place.state or _countries()[0].get(place.country or "")
        where = f"{place.city}, {area}" if area else place.city
        said = f"No address in this table is in the city {where}."
        if area:
            search, _ = await self._city(reader, table, _Place(place.city, None, None))
            if total := await reader.total(table, search) if search else 0:
                reader.notes.append(f"{said} Without {area} {total:,} records would fit.")
                return {}
        _, close = await self._alike(reader, table, table.city, place.city)
        hint = f" Cities close to it are {', '.join(close[:3])}." if close else ""
        reader.notes.append(f"{said}{hint}")
        return {}

    async def _device(self, reader: _Reader, table: _Table, typed: str) -> str | None:
        """The search for a device type or brand, or None when the words say nothing."""
        words = _plain(typed).split()
        if not words:
            raise InvalidOptions("product needs letters or digits from the Latin alphabet")
        wanted = [word for word in words if word not in _PLAIN_WORDS]
        if not wanted or wanted == ["medical"]:
            reader.notes.append(f"{typed} covers every record, so it was not used.")
            return None
        types = _either(table.product, _device_words(wanted))
        total = await reader.total(table, types)
        firm = [word for word in wanted if word not in _VAGUE_WORDS] or wanted
        if firm != wanted:
            vague = " and ".join(word for word in wanted if word not in firm)
            looser = _either(table.product, _device_words(firm))
            more = await reader.total(table, looser)
            if total and more > total:
                reader.notes.append(
                    f"{total:,} records in this table hold all of {typed}. Without {vague} it is "
                    f"{more:,}."
                )
            elif more:
                types, wanted, total = looser, firm, more
                reader.notes.append(f"No device name holds {typed}, so {vague} was left out.")
        if not table.brand:
            return types
        if not total:
            hint = await self._type_names(reader, table, firm)
            reader.notes.append(
                f"No device type holds {typed}, so only brands were matched. {hint}"
            )
        elif len(wanted) > 1:
            reader.notes.append(
                f"The words of {typed} may come from two different devices on one listing."
            )
        return f"{types} OR {table.brand}:{_quoted([' '.join(words)])}"

    async def _type_names(self, reader: _Reader, table: _Table, words: list[str]) -> str:
        """What the FDA calls devices with one of these words. The last word says the most."""
        said, field = "The FDA has its own names for device types.", table.product[-1]
        for word in reversed(words):
            types = await reader.count(
                table, f"{field}:{_quoted(_numbers(word))}", f"{field}.exact"
            )
            if types:
                return f"{said} Its names with {word} are {' or '.join(list(types)[:5])}."
        return said

    async def _filters(
        self, reader: _Reader, table: _Table, options: _Filters
    ) -> dict[str, str] | None:
        """One search for each filter by name, or None when a name fits nothing."""
        found: dict[str, str] = {}
        if options.zip:
            exact = f'"{options.zip}"' if len(options.zip) == 5 else f"{options.zip}*"
            # Other countries have postal codes with the same digits.
            found["zip"] = f"{table.zip}:{exact} AND ({_in_country(table, 'US')}"
            found["zip"] += f' OR {table.country}:"PR")' if table.country else ")"
        if options.product_code:
            found["product_code"] = f'{table.product_code}:"{options.product_code}"'
        if options.specialty:
            found["specialty"] = f'{table.specialty}.exact:"{options.specialty}"'
        if options.device_class:
            found["device_class"] = f'{table.device_class}:"{options.device_class}"'
        if options.since or options.until:
            since, until = options.since or date(1900, 1, 1), options.until or date(2100, 1, 1)
            found["date"] = f"{table.date}:[{since} TO {until}]"
        if options.product and (device := await self._device(reader, table, options.product)):
            found["product"] = device
        if options.company:
            company = await self._company(reader, table, options.company)
            if not company:
                return None
            found["company"] = company
        if options.city:
            place = await self._place(reader, table, options)
            return {**found, **place} if place else None
        country = cast("str | None", getattr(options, "country", None))
        return {**_borders(reader, table, options.state, country), **found}

    async def _listing_filters(
        self, reader: _Reader, options: _ListingFilters
    ) -> dict[str, str] | None:
        found = await self._filters(reader, _LISTINGS, options)
        if found is None:
            return None
        if options.activity == "import":
            found["activity"] = "registration.initial_importer_flag:Y"
        elif options.activity:
            found["activity"] = f'establishment_type.exact:"{_ACTIVITIES[options.activity]}"'
        if options.registration_number:
            found["registration_number"] = f'{_SITE}:"{options.registration_number}"'
        if options.clearance_number:
            number = options.clearance_number.upper()
            fields = ("k_number", "pma_number", "products.openfda.k_number")
            found["clearance_number"] = _either(fields, f'"{number}"')
        return found

    async def _why_empty(
        self, reader: _Reader, table: _Table, found: dict[str, str], product: str | None
    ) -> None:
        """Say how many records would fit without each filter, and how the FDA names the device."""
        if len(found) < 2:
            reader.notes.append("Nothing in this table fits the filter.")
        else:
            names = list(found)[-6:]
            totals = await asyncio.gather(
                *(
                    reader.total(table, _joined(v for k, v in found.items() if k != name))
                    for name in names
                )
            )
            helps = sorted(zip(totals, names, strict=True), reverse=True)
            reader.notes += [
                f"Without the {name} filter {total:,} records would fit."
                for total, name in helps[:3]
                if total
            ] or ["Nothing fits even if you drop any one filter."]
        if product and "product" in found and "own names" not in " ".join(reader.notes):
            reader.notes.append(await self._type_names(reader, table, _plain(product).split()))

    # Operations

    async def _establishments(self, reader: _Reader, options: EstablishmentSearch) -> _Answer:
        found = await self._listing_filters(reader, options)
        key = _OWNER if options.waiting else _SITE
        counts: dict[str, int] = {}
        capped = False
        if found is not None:
            if options.waiting:
                found["waiting"] = _WAITING
                reader.notes.append(
                    "total, limit and offset count owners here, and one owner may have several "
                    "sites."
                )
            counts = await reader.count(_LISTINGS, _joined(found.values()), key)
            capped = len(counts) >= _MOST_VALUES
            nameless = counts.pop("", 0)
            if nameless and not options.waiting:
                reader.notes.append(
                    f"{nameless:,} more listings belong to companies that still wait for a "
                    "registration number. Set waiting to true to see them."
                )
            elif not counts:
                await self._why_empty(reader, _LISTINGS, found, options.product)
        shown = list(counts.items())[options.offset : options.offset + options.limit]
        listings, big = await self._site_listings(
            reader, _joined((found or {}).values()), key, shown
        )
        order = {number: place for place, (number, _) in enumerate(shown)}
        sites: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        for row in listings:
            held = row["registration"]
            number = held["registration_number"] or held["owner_operator"]["owner_operator_number"]
            sites.setdefault((number, held["name"], held["address_line_1"]), []).append(row)
        rows = [
            self._maker(group, big.get(name[0], 0))
            for name, group in sorted(sites.items(), key=lambda site: order.get(site[0][0], 99))
        ]
        if capped:
            reader.notes.append(
                "More than 1,000 sites fit and openFDA only names the 1,000 with the most "
                "listings. Add a city, ZIP, product or activity to reach the others."
            )
        if counts and not shown:
            reader.notes.append(f"offset is past the last of {len(counts):,} sites.")
        if rows:
            reader.notes += [
                "Sites with the most listings come first. activities, device_types and "
                "brand_names cover only the listings that fit the filters.",
                _PERSON_NOTE,
            ]
        reader.notes.append(_LISTING_NOTE)
        total = None if capped else len(counts)
        end = options.offset + len(shown)
        more = bool(shown) and end < len(counts)
        return (
            {
                "establishments": cast("list[JsonValue]", rows),
                "count": len(rows),
                "total": total,
                "more_than_1000": capped,
            },
            [self._maker_item(row) for row in rows],
            Page(total=total, next_cursor=str(end) if more else None),
        )

    async def _site_listings(
        self, reader: _Reader, search: str, key: str, shown: list[tuple[str, int]]
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """The listings of these sites in few reads, and the full number for a site over 1,000.

        openFDA counts are a little low in a long list, so a read is only filled to nine tenths.
        """
        batches: list[tuple[list[str], int]] = []
        for number, listings in shown:
            if batches and batches[-1][1] + listings <= _MOST_ROWS * 0.9:
                numbers, size = batches.pop()
                batches.append(([*numbers, number], size + listings))
            else:
                batches.append(([number], listings))
        searches = [
            _joined([search] * bool(search) + [f"{key}:{_quoted(numbers)}"])
            for numbers, _ in batches
        ]
        replies = await asyncio.gather(
            *(reader.rows(_LISTINGS, sought, _MOST_ROWS) for sought in searches)
        )
        rows: list[dict[str, Any]] = []
        big: dict[str, int] = {}
        for sought, (numbers, _), (part, total) in zip(searches, batches, replies, strict=True):
            rows += part
            if total > len(part) and len(numbers) > 1:
                rows += (await reader.rows(_LISTINGS, sought, _MOST_ROWS, _MOST_ROWS))[0]
            elif total > len(part):
                big[numbers[0]] = total
        if big:
            reader.notes.append(
                "A site here has more than 1,000 listings, so its device_types and brand_names "
                "come from the first 1,000."
            )
        return rows, big

    async def _products(self, reader: _Reader, options: ProductSearch) -> _Answer:
        found = await self._listing_filters(reader, options)
        raw, total = await self._page(reader, _LISTINGS, found, options)
        rows = [self._listing(row) for row in raw]
        if rows:
            reader.notes += [
                "Each row is one listing at one site, newest first. The same product can appear "
                "again for its owner, its contract maker and its sterilizer. brand_names is empty "
                "when the record gives none.",
                _PERSON_NOTE,
            ]
        reader.notes.append(_LISTING_NOTE)
        items: list[Primitive] = [self._listing_item(row) for row in rows]
        return self._answer("products", rows, items, total, options.offset)

    async def _page(
        self,
        reader: _Reader,
        table: _Table,
        found: dict[str, str] | None,
        options: ProductSearch | ClearanceSearch | ApprovalSearch,
    ) -> tuple[list[dict[str, Any]], int]:
        if found is None:
            return [], 0
        limit, offset = options.limit, options.offset
        rows, total = await reader.rows(
            table, _joined(found.values()), limit, offset, f"{table.date}:desc"
        )
        if not total and offset:
            total = await reader.total(table, _joined(found.values()))
        if not total:
            await self._why_empty(reader, table, found, options.product)
        elif not rows:
            reader.notes.append(f"offset is past the last of {total:,} records.")
        if total > _MOST_SKIP + limit:
            reader.notes.append("openFDA only shows the first 25,000. Add dates to see the rest.")
        return rows, total

    @staticmethod
    def _answer(
        name: str, rows: list[dict[str, Any]], items: list[Primitive], total: int, offset: int
    ) -> _Answer:
        end = offset + len(rows)
        more = bool(rows) and end < total and end <= _MOST_SKIP
        return (
            {name: cast("list[JsonValue]", rows), "count": len(rows), "total": total},
            items,
            Page(total=total, next_cursor=str(end) if more else None),
        )

    async def _rank(self, reader: _Reader, options: ListingRank) -> _Answer:
        found = await self._listing_filters(reader, options)
        field = {
            "device_type": "products.openfda.device_name.exact",
            "specialty": "products.openfda.medical_specialty_description.exact",
            "state": "registration.state_code",
            "country": "registration.iso_country_code",
            "activity": "establishment_type.exact",
        }[options.group_by]
        groups: dict[str, int] = {}
        if found is not None:
            groups = await reader.count(_LISTINGS, _joined(found.values()), field)
            blank = groups.pop("", 0)
            if blank and options.group_by == "state":
                reader.notes.append(f"{blank:,} listings are outside the USA and have no state.")
            if not groups:
                await self._why_empty(reader, _LISTINGS, found, options.product)
        shown = list(groups.items())[options.offset : options.offset + options.limit]
        makers = await asyncio.gather(
            *(
                reader.count(
                    _LISTINGS,
                    _joined([*(found or {}).values(), f"{field}:{_quoted([name])}"]),
                    _SITE,
                )
                for name, _ in shown
            )
        )
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        for (name, listings), sites in zip(shown, makers, strict=True):
            capped = len(sites) >= _MOST_VALUES
            sites.pop("", None)
            row: dict[str, JsonValue] = {
                options.group_by: name,
                "listings": listings,
                "establishments": len(sites),
                "establishments_is_a_minimum": capped,
            }
            if options.group_by == "country":
                row["country_name"] = _countries()[0].get(name)
            rows.append(row)
            items.append(
                Observation(
                    id=f"{self.provider_id}:{options.group_by}:{_digest(row)}",
                    provider=self.provider_id,
                    title=f"{name}: {listings:,} listings at {len(sites):,} sites",
                    metric="FDA device listings",
                    value=listings,
                    unit="listings",
                    dimensions={options.group_by: name},
                    attributes=row,
                )
            )
        if groups and not shown:
            reader.notes.append(f"offset is past the last of {len(groups):,} groups.")
        if rows:
            reader.notes.append(
                "Groups with the most listings come first, which is not always the order by "
                "makers. establishments counts the sites with a registration number. openFDA stops "
                "at 1,000, so establishments_is_a_minimum marks a group that has more. A listing "
                "with several device types or activities counts in each."
            )
        reader.notes.append(_LISTING_NOTE)
        total = len(groups) if len(groups) < _MOST_VALUES else None
        end = options.offset + len(shown)
        more = bool(shown) and end < len(groups)
        return (
            {"groups": rows, "count": len(rows), "total": total, "group_by": options.group_by},
            items,
            Page(total=total, next_cursor=str(end) if more else None),
        )

    async def _clearances(self, reader: _Reader, options: ClearanceSearch) -> _Answer:
        found = await self._filters(reader, _CLEARED, options)
        if found is not None and options.clearance_number:
            found["clearance_number"] = f'k_number:"{options.clearance_number.upper()}"'
        if found is not None and options.de_novo:
            found["de_novo"] = "k_number:DEN*"
        raw, total = await self._page(reader, _CLEARED, found, options)
        rows = [_clearance(row) for row in raw]
        reader.notes.append(
            "Newest decisions come first. A 510(k) clearance means the FDA found the device much "
            "like one already on the market. It is not FDA approval. contact is the person named "
            f"on the application, and the FDA gives no phone or email here. {_DECISION_NOTE}"
        )
        items = [
            self._decision_item(row, str(row["clearance_number"]), "device_name") for row in rows
        ]
        return self._answer("clearances", rows, items, total, options.offset)

    async def _approvals(self, reader: _Reader, options: ApprovalSearch) -> _Answer:
        found = await self._filters(reader, _APPROVED, options)
        if found is not None and options.pma_number:
            found["pma_number"] = f'pma_number:"{options.pma_number.upper()}"'
        if found is not None and not options.include_changes:
            found["first approvals only"] = "NOT supplement_number:S*"
            reader.notes.append(
                "Only first approvals are here. Set include_changes to true for later changes."
            )
        raw, total = await self._page(reader, _APPROVED, found, options)
        rows = [_approval(row) for row in raw]
        reader.notes.append(
            "Newest decisions come first. decision_code APPR means approved. The table names no "
            f"contact person. {_DECISION_NOTE}"
        )
        if any(row["decision"] is None for row in rows):
            reader.notes.append(_UNLABELED_NOTE)
        items = [
            self._decision_item(
                row, f"{row['pma_number']}{row['supplement_number'] or ''}", "trade_name"
            )
            for row in rows
        ]
        return self._answer("approvals", rows, items, total, options.offset)

    # Rows

    def _maker(self, group: list[dict[str, Any]], listings: int) -> dict[str, Any]:
        """One site with what its listings say together."""
        devices = [device for row in group for device in _objects(row.get("products"))]
        types = Counter(
            (device["openfda"].get("device_name"), device["product_code"]) for device in devices
        )
        brands = Counter(
            brand for row in group for name in row["proprietary_name"] if (brand := _text(name))
        )
        activities = Counter(kind for row in group for kind in row["establishment_type"])
        listed = sorted(device["created_date"] for device in devices if device["created_date"])
        return {
            **_site(group[0]["registration"]),
            "activities": [kind for kind, _ in activities.most_common()],
            "listings": listings or len(group),
            "device_types": [
                {"name": name, "product_code": code, "listings": number}
                for (name, code), number in types.most_common(10)
            ],
            "device_type_count": len(types),
            "brand_names": [name for name, _ in brands.most_common(20)],
            "brand_name_count": len(brands),
            "first_listed": listed[0] if listed else None,
            "last_listed": listed[-1] if listed else None,
        }

    @staticmethod
    def _listing(row: dict[str, Any]) -> dict[str, Any]:
        devices = _objects(row.get("products"))
        return {
            "brand_names": [name for name in map(_text, row["proprietary_name"]) if name],
            "devices": [
                {
                    "device_type": _text(device["openfda"].get("device_name")),
                    "product_code": device["product_code"],
                    "device_class": _text(device["openfda"].get("device_class")),
                    "specialty": _text(device["openfda"].get("medical_specialty_description")),
                    "regulation_number": _text(device["openfda"].get("regulation_number")),
                    "listed_on": _text(device["created_date"]),
                }
                for device in devices
            ],
            "clearance_number": _text(row.get("k_number")) or _text(row.get("pma_number")),
            "activities": row["establishment_type"],
            "establishment": _site(row["registration"]),
        }

    def _maker_item(self, row: dict[str, Any]) -> Primitive:
        number = row["registration_number"] or f"owner-{row['owner_operator']['number']}"
        identifiers = {
            "fda_registration_number": row["registration_number"],
            "fda_fei_number": row["fei_number"],
            "fda_owner_operator_number": row["owner_operator"]["number"],
        }
        place = ", ".join(filter(None, (row["city"], row["state"], row["country_name"])))
        return Organization(
            id=f"{self.provider_id}:{number}",
            provider=self.provider_id,
            title=row["name"] or "Site without a name",
            name=row["name"] or "Site without a name",
            legal_name=row["owner_operator"]["name"],
            summary=f"{row['listings']:,} FDA device listings. {'. '.join(row['activities'])}.",
            industry="Medical devices",
            location=place or None,
            url=row["record_url"],
            identifiers={name: value for name, value in identifiers.items() if value},
            labels=row["activities"],
            attributes=row,
        )

    def _listing_item(self, row: dict[str, Any]) -> Primitive:
        devices, site = row["devices"], row["establishment"]
        kinds = [device["device_type"] for device in devices if device["device_type"]]
        name = (row["brand_names"] or kinds or ["Device without a name"])[0]
        return Product(
            id=f"{self.provider_id}:listing:{_digest(row)}",
            provider=self.provider_id,
            title=f"{name} by {site['name']}",
            name=name,
            brand=row["brand_names"][0] if row["brand_names"] else None,
            description="; ".join(kinds) or None,
            url=site["record_url"],
            identifiers={
                key: value
                for key, value in (
                    ("fda_registration_number", site["registration_number"]),
                    ("fda_clearance_number", row["clearance_number"]),
                )
                if value
            },
            published_at=max(filter(None, (_day(d["listed_on"]) for d in devices)), default=None),
            attributes=row,
        )

    def _decision_item(self, row: dict[str, Any], number: str, name: str) -> Primitive:
        company = row["company"] or "Company not named"
        return Filing(
            id=f"{self.provider_id}:{number}",
            provider=self.provider_id,
            title=f"{row[name] or 'Device without a name'} by {company}",
            url=row["record_url"],
            identifiers={"fda_decision_number": number},
            published_at=_day(row["decision_date"]),
            entity_name=company,
            form_type=row["kind"],
            filed_at=_day(row["received_date"]),
            accession_number=number,
            attributes=row,
        )


def _digest(row: dict[str, Any]) -> str:
    return sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()[:16]


def _record_url(table: _Table, search: str) -> str:
    return f"{_BASE}/{table.path}.json?search={search}"


def _where(held: dict[str, Any], street: tuple[str, str]) -> dict[str, Any]:
    """One address. FDA codes for places abroad look like PK-PB, or TW-NOTA when not given."""
    code = held.get("iso_country_code") or held.get("country_code")
    state = _text(held.get("state_province")) or _text(held.get("state_code") or held.get("state"))
    return {
        "address": _join(*(held.get(line) for line in street)),
        "city": _text(held.get("city")),
        "state": None if state and state.endswith("-NOTA") else state,
        "zip": _join(held.get("zip"), held.get("zip_ext"))
        or _text(held.get("postal_code"))
        or _text(held.get("zip_code")),
        "country": _text(code),
        "country_name": _countries()[0].get(str(code)),
    }


def _site(held: dict[str, Any]) -> dict[str, Any]:
    """The site, its owner and its published contacts."""
    lines = ("address_line_1", "address_line_2")
    owner = held["owner_operator"]
    person = owner.get("official_correspondent") or {}
    agent = held.get("us_agent") or {}
    number = _text(held["registration_number"])
    search = f"{_SITE}:{number}" if number else f"{_OWNER}:{owner['owner_operator_number']}"
    return {
        "name": _text(held["name"]),
        "registration_number": number,
        "fei_number": _text(held["fei_number"]),
        "registration_status": _STATUS.get(held["status_code"], held["status_code"]),
        "registered_through": _text(held["reg_expiry_date_year"]),
        "initial_importer": held["initial_importer_flag"] == "Y",
        **_where(held, lines),
        "owner_operator": {
            "name": _text(owner["firm_name"]),
            "number": _text(owner["owner_operator_number"]),
            **_where(owner.get("contact_address") or {}, ("address_1", "address_2")),
        },
        "official_correspondent": {
            "name": _join(
                person.get("first_name"), person.get("middle_initial"), person.get("last_name")
            ),
            "company": _text(person.get("subaccount_company_name")),
            "phone": _phone(person.get("phone_number")),
        }
        if person
        else None,
        "us_agent": {
            "name": _text(agent.get("name")),
            "company": _text(agent.get("business_name")),
            "phone": _agent_phone(agent, "bus_phone"),
            "fax": _agent_phone(agent, "fax"),
            "email": _text(agent.get("email_address")),
            **_where(agent, lines),
        }
        if agent
        else None,
        "record_url": _record_url(_LISTINGS, search),
    }


def _agent_phone(agent: dict[str, Any], kind: str) -> str | None:
    area, number, extension = (
        str(agent.get(f"{kind}_{part}") or "") for part in ("area_code", "num", "extn")
    )
    return _phone(f"-{area}-{number}-{extension}")


def _device(row: dict[str, Any]) -> dict[str, Any]:
    kind = row.get("openfda") or {}
    return {
        "device_type": _text(kind.get("device_name")),
        "product_code": _text(row["product_code"]),
        "device_class": _text(kind.get("device_class")),
        "specialty": _text(row["advisory_committee_description"]),
        "regulation_number": _text(kind.get("regulation_number")),
    }


def _clearance(row: dict[str, Any]) -> dict[str, Any]:
    number = str(row["k_number"])
    return {
        "clearance_number": number,
        "kind": "De Novo" if number.startswith("DEN") else "510(k)",
        "company": _text(row["applicant"]),
        "contact": _text(row["contact"]),
        "device_name": _text(row["device_name"]),
        "decision_date": _text(row["decision_date"]),
        "received_date": _text(row["date_received"]),
        # The FDA publishes Unknown as the text for this code.
        "decision": "De Novo granted"
        if row["decision_code"] == "DENG"
        else _text(row["decision_description"]),
        "decision_code": _text(row["decision_code"]),
        "review_type": _text(row["clearance_type"]),
        "third_party_review": row["third_party_flag"] == "Y",
        "expedited": row["expedited_review_flag"] == "Y",
        "public_document": _text(row["statement_or_summary"]),
        **_device(row),
        **_where(row, ("address_1", "address_2")),
        "record_url": _record_url(_CLEARED, f"k_number:{number}"),
    }


def _approval(row: dict[str, Any]) -> dict[str, Any]:
    number, change = str(row["pma_number"]), _text(row["supplement_number"])
    search = f"pma_number:{number}"
    if change:
        search += f"+AND+supplement_number:{change}"
    place = _where(row, ("street_1", "street_2"))
    return {
        "pma_number": number,
        "supplement_number": change,
        "kind": "PMA change" if change else "PMA approval",
        "company": _text(row["applicant"]),
        "trade_name": _text(row["trade_name"]),
        "generic_name": _text(row["generic_name"]),
        "decision_date": _text(row["decision_date"]),
        "received_date": _text(row["date_received"]),
        "decision": _DECISIONS.get(row["decision_code"]),
        "decision_code": _text(row["decision_code"]),
        "change_type": _text(row["supplement_type"]),
        "change_reason": _text(row["supplement_reason"]),
        "approval_statement": _text(row["ao_statement"]),
        "docket_number": _text(row["docket_number"]),
        "expedited": row["expedited_review_flag"] == "Y",
        **_device(row),
        **{key: value for key, value in place.items() if not key.startswith("country")},
        "record_url": _record_url(_APPROVED, search),
    }


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [DeviceMakersAdapter(settings, http)]
