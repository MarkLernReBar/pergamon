"""Federal grants that are open, forecast, closed or archived, from the Grants.gov search service.

This is money still to be won. The usaspending provider shows money already awarded and who won it.
Both carry the assistance listing number of the program, so one leads to the other.

The search reply has a title, an agency and dates. It has no amounts, contacts or applicant types.
Those come from one more request for each row, so a filter on amount can only test a bounded number
of opportunities. The answer says how many it tested. The search also covers the attached
documents, which this module does not open, so a row says where its words were found.
"""

from __future__ import annotations

import asyncio
import html
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from difflib import get_close_matches
from itertools import islice, product
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success, note_unread
from pergamon.primitives import Document
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory

_HOSTS = ("api.grants.gov",)
_API = "https://api.grants.gov/v1/api"
_PAGE = "https://www.grants.gov/search-results-detail"
_LICENSE = (
    "Records of the U.S. government. This product uses the Grants.gov API but is not endorsed or "
    "certified by the U.S. Department of Health and Human Services. Check the terms on "
    "www.grants.gov before you republish the records."
)
# The publisher can send this many rows in about four seconds.
_MAX_ROWS = 10_000
# One request each, at about nine a second.
_MAX_CHECKED = 80
_BATCH = 20
_CACHE_SECONDS = 3_600
_EASTERN = timezone(timedelta(hours=-5))
_OLD_FORECAST = timedelta(days=730)

Status = Literal["open", "forecasted", "closed", "archived"]
_STATUSES: dict[Status, str] = {
    "open": "posted",
    "forecasted": "forecasted",
    "closed": "closed",
    "archived": "archived",
}
_STATUS_NAMES = {code: name for name, code in _STATUSES.items()}

Applicant = Literal[
    "city",
    "county",
    "state",
    "school_district",
    "special_district",
    "tribe",
    "housing_authority",
    "university",
    "nonprofit",
    "small_business",
    "large_business",
    "individual",
]
_APPLICANTS: dict[Applicant, tuple[str, ...]] = {
    "city": ("02",),
    "county": ("01",),
    "state": ("00",),
    "school_district": ("05",),
    "special_district": ("04",),
    "tribe": ("07", "11"),
    "housing_authority": ("08",),
    "university": ("06", "20"),
    "nonprofit": ("12", "13"),
    "small_business": ("23",),
    "large_business": ("22",),
    "individual": ("21",),
}
_ANYONE = "99"
_SEE_TEXT = "25"
_APPLICANT_LABELS = {
    _ANYONE: "Anyone, unless eligibility_text limits it",
    _SEE_TEXT: "Others, explained in eligibility_text",
}
# Applicants named at the end of a question, such as cybersecurity grants for cities.
_APPLICANT_WORDS: dict[str, tuple[Applicant, ...]] = {
    "cities": ("city",),
    "towns": ("city",),
    "municipalities": ("city",),
    "counties": ("county",),
    "local governments": ("city", "county"),
    "cities and counties": ("city", "county"),
    "states": ("state",),
    "school districts": ("school_district",),
    "special districts": ("special_district",),
    "tribes": ("tribe",),
    "housing authorities": ("housing_authority",),
    "universities": ("university",),
    "colleges": ("university",),
    "nonprofits": ("nonprofit",),
    "nonprofit organizations": ("nonprofit",),
    "small businesses": ("small_business",),
    "individuals": ("individual",),
}
_FOR_APPLICANTS = re.compile(rf"\bfor ({'|'.join(sorted(_APPLICANT_WORDS, key=len)[::-1])})$")

Category = Literal[
    "affordable_care_act",
    "agriculture",
    "arts",
    "business",
    "community_development",
    "consumer_protection",
    "disaster_relief",
    "education",
    "employment",
    "energy",
    "energy_infrastructure",
    "environment",
    "food",
    "health",
    "housing",
    "humanities",
    "information",
    "infrastructure_act",
    "law_and_justice",
    "natural_resources",
    "opportunity_zones",
    "recovery_act",
    "recreation",
    "regional_development",
    "science",
    "social_services",
    "transportation",
    "other",
]
_CATEGORIES: dict[Category, str] = {
    "affordable_care_act": "ACA",
    "agriculture": "AG",
    "arts": "AR",
    "business": "BC",
    "community_development": "CD",
    "consumer_protection": "CP",
    "disaster_relief": "DPR",
    "education": "ED",
    "employment": "ELT",
    "energy": "EN",
    "energy_infrastructure": "EIC",
    "environment": "ENV",
    "food": "FN",
    "health": "HL",
    "housing": "HO",
    "humanities": "HU",
    "information": "IS",
    "infrastructure_act": "IIJ",
    "law_and_justice": "LJL",
    "natural_resources": "NR",
    "opportunity_zones": "OZ",
    "recovery_act": "RA",
    "recreation": "RT",
    "regional_development": "RD",
    "science": "ST",
    "social_services": "ISS",
    "transportation": "T",
    "other": "O",
}
FundingType = Literal["grant", "cooperative_agreement", "procurement_contract", "other"]
_FUNDING_TYPES: dict[FundingType, str] = {
    "grant": "G",
    "cooperative_agreement": "CA",
    "procurement_contract": "PC",
    "other": "O",
}
Sort = Literal["best_match", "closing_soon", "newest"]
# The publisher sorts before it cuts a long list, so the cut keeps the rows that matter.
_SERVER_SORT: dict[Sort, str] = {
    "best_match": "",
    "closing_soon": "closeDate|desc",
    "newest": "openDate|desc",
}

_FILLERS = frozenset(
    "a about an and any apply applying are at available be buy buying by can cover covers current "
    "currently deadline deadlines do does due eligible federal find for forecast forecasted from "
    "fund funded funding funds get give gov government grant grants help how i in is list looking "
    "many me money much need new nofo nofos of on open opportunities opportunity or our pay paying "
    "pays planned program programs purchase purchasing show that the there to upcoming us we what "
    "when where which who will with".split()
)
# The publisher matches most plurals itself, but not these.
_SPELLINGS = {
    "bus": ("bus", "buses"),
    "cybersecurity": ("cybersecurity", "cyber security"),
    "firefighter": ("firefighter", "firefighting", "fire fighter"),
    "wastewater": ("wastewater", "waste water"),
    "stormwater": ("stormwater", "storm water"),
    "healthcare": ("healthcare", "health care"),
    "childcare": ("childcare", "child care"),
    "child": ("child", "children"),
}
_SPELLING_OF = {
    spelling.replace(" ", "[ -]?"): name
    for name, spellings in _SPELLINGS.items()
    for spelling in (*spellings, f"{name}s")
}
_MATCHED_ON = ("title", "exact_phrase", "all_words", "similar_spelling", "some_words")
# With fewer matches than this, the words are checked for typing errors.
_FEW = 5
# A search with more parts than about 200 comes back empty, without an error.
_MAX_JOINED = 8

# Short names that the published names and codes do not hold. USDOT is the code of the Treasury.
_AGENCY_ALIASES = {
    "usdot": ("DOT",),
    "doj": ("USDOJ",),
    "doe": ("DOE", "PAMS"),
    "samhsa": ("HHS-SAMHS",),
    "federal emergency management agency": ("DHS-DHS",),
    "usace": ("DOD-COE",),
    "navy": ("DOD-ONR",),
}
_AGENCY_FILLERS = frozenset({"the", "of", "and", "for", "us", "u", "s", "department", "dept"})

_TAG = re.compile(r"</?[a-z][^<>]*>", re.IGNORECASE)
_LINK = re.compile(r"<a\b[^<>]*?href=[\"'](https?://[^\"']+)[\"'][^<>]*>(.*?)</a>", re.I | re.S)
_INLINE = re.compile(r"</?(?:a|b|em|font|i|span|strong|su[bp]|u)\b[^<>]*>", re.IGNORECASE)
_BREAK = re.compile(r"<(?:br|/p|/li|/div|/h\d|/tr|/ul|/ol)\b[^<>]*>", re.IGNORECASE)
_EMAIL = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")
_ID = re.compile(r"(?:https?://)?(?:www\.)?grants\.gov/\S*?(\d{1,9})/?|(\d{1,9})")
_CONTACT_LABEL = "This is the agency's published contact. The name may be one employee's."
_WHERE_AMOUNTS = (
    "Agencies often type 0 or none when they state no amount, so those show as null. The attached "
    "announcement may still give a figure."
)
_SEARCH_NOTE = (
    "The search also covers attached documents, so a row may only mention the words in passing. "
    "award_ceiling and award_floor are the largest and smallest single award. total_funding is the "
    "whole program. "
) + _WHERE_AMOUNTS

Facts = dict[str, JsonValue]
Raw = dict[str, Any]


class OpportunitySearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description=(
            "What the money buys or a program name, such as school buses, cybersecurity or police "
            "equipment. Rows with the words in the title come first. Use few words."
        ),
    )
    status: list[Status] = Field(
        default_factory=lambda: cast("list[Status]", ["open", "forecasted"]),
        min_length=1,
        max_length=4,
        description=(
            "open takes applications now. forecasted is planned and not yet open. closed is past "
            "its deadline. archived is older."
        ),
    )
    who_can_apply: list[Applicant] = Field(
        default_factory=list,
        max_length=12,
        description=(
            "Who the applicant is, such as city, school_district or small_business. Any one of "
            "them is enough. Rows that explain eligibility only in text are kept and marked."
        ),
    )
    listed_only: bool = Field(
        default=False,
        description=(
            "With who_can_apply, true drops rows that explain eligibility only in their text."
        ),
    )
    agency: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description=(
            "Department or agency, as a name, short name or code, such as Transportation, FTA, "
            "FEMA or Environmental Protection Agency. A department includes its agencies."
        ),
    )
    category: list[Category] = Field(
        default_factory=list,
        max_length=10,
        description=(
            "Broad subject the agency picked. Clean school buses can sit under environment, so "
            "leave this out when you search by words."
        ),
    )
    funding_type: list[FundingType] = Field(
        default_factory=list, max_length=4, description="Kind of funding agreement."
    )
    assistance_listing: str | None = Field(
        default=None,
        pattern=r"^\d{2}\.[0-9A-Za-z]{3}$",
        description="Assistance listing number of the program, once called CFDA, such as 66.039.",
    )
    closing_within_days: int | None = Field(
        default=None,
        ge=0,
        le=3_650,
        description="Only deadlines from today to this many days ahead.",
    )
    closes_from: date | None = Field(default=None, description="Earliest deadline to include.")
    closes_to: date | None = Field(default=None, description="Latest deadline to include.")
    posted_within_days: int | None = Field(
        default=None, ge=0, le=3_650, description="Only those posted in this many past days."
    )
    min_award: int | None = Field(
        default=None,
        ge=1,
        le=100_000_000_000,
        description="The largest single award is at least this many dollars.",
    )
    max_award: int | None = Field(
        default=None,
        ge=1,
        le=100_000_000_000,
        description="The largest single award is at most this many dollars.",
    )
    min_total_funding: int | None = Field(
        default=None,
        ge=1,
        le=1_000_000_000_000,
        description="The whole program has at least this many dollars.",
    )
    details: bool = Field(
        default=True,
        description=(
            "true adds amounts, who can apply, the contact and a summary to each row. false is "
            "faster."
        ),
    )
    sort: Sort | None = Field(
        default=None,
        description=(
            "closing_soon puts the next deadline first, then rows without one by posted date. The "
            "default is best_match with words and closing_soon without."
        ),
    )
    limit: int = Field(default=10, ge=1, le=50, description="How many opportunities to return.")
    offset: int = Field(
        default=0, ge=0, le=_MAX_ROWS, description="How many to skip. Use next_offset to go on."
    )

    @field_validator("query")
    @classmethod
    def _has_letters_or_digits(cls, value: str | None) -> str | None:
        if value and not _letters(value):
            raise ValueError("Use English words, because Grants.gov notices are in English")
        return value

    @model_validator(mode="after")
    def _ordered(self) -> OpportunitySearch:
        if self.closes_from and self.closes_to and self.closes_from > self.closes_to:
            raise ValueError("closes_from is after closes_to")
        if self.closing_within_days is not None and (self.closes_from or self.closes_to):
            raise ValueError("Use closing_within_days or the closes dates, not both")
        if self.min_award and self.max_award and self.min_award > self.max_award:
            raise ValueError("min_award is larger than max_award")
        return self

    @property
    def by_amount(self) -> bool:
        return any((self.min_award, self.max_award, self.min_total_funding))


class OpportunityGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    opportunity_id: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "The opportunity_id from a search, such as 363936. The address of its Grants.gov page "
            "works too."
        ),
    )
    number: str | None = Field(
        default=None,
        min_length=3,
        max_length=60,
        description="The funding opportunity number, such as EPA-OAR-OTAQ-26-01.",
    )

    @field_validator("opportunity_id", mode="before")
    @classmethod
    def _plain_id(cls, value: Any) -> Any:
        if value is None or isinstance(value, bool):
            return value
        found = _ID.fullmatch(str(value).strip())
        plain = int(found[1] or found[2]) if found else 0
        if not plain:
            raise ValueError("Use the opportunity_id from a search. Use number for a number")
        return str(plain)

    @field_validator("number")
    @classmethod
    def _has_letters_or_digits(cls, value: str | None) -> str | None:
        if value and not _letters(value):
            raise ValueError("Use a funding opportunity number such as EPA-OAR-OTAQ-26-01")
        return value

    @model_validator(mode="after")
    def _one(self) -> OpportunityGet:
        if bool(self.opportunity_id) == bool(self.number):
            raise ValueError("Give either opportunity_id or number")
        return self


# Text, dates and money


def _plain(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text)
    return "".join(c for c in folded if not unicodedata.combining(c)).casefold()


def _letters(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _plain(text))


def _text(value: Any) -> str | None:
    """Plain text with its line breaks. Some agencies paste HTML that was escaped once already."""
    text = str(value or "")
    for _ in range(2):
        text = _LINK.sub(lambda m: m[2] if m[1] in m[2] else f"{m[2]} ({m[1]})", text)
        text = html.unescape(_TAG.sub(" ", _BREAK.sub("\n", _INLINE.sub("", text))))
    lines = (" ".join(line.split()) for line in text.splitlines())
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return None if text in ("", "undefined") else text


def _line(value: Any, most: int | None = None) -> str | None:
    text = " ".join((_text(value) or "").split())
    if most and len(text) > most:
        text = text[:most].rsplit(" ", 1)[0] + " ..."
    return text or None


def _day(value: Any) -> str | None:
    """The day in 01/22/2027, 2027-01-22 or Jan 22, 2027 12:00:00 AM EST, as 2027-01-22."""
    text = " ".join(str(value or "").split()[:3])
    for layout in ("%m/%d/%Y", "%Y-%m-%d", "%b %d, %Y"):
        try:
            return datetime.strptime(text, layout).date().isoformat()
        except ValueError:
            continue
    return None


def _number(value: Any) -> int | None:
    text = str(value if value is not None else "").replace(",", "")
    return int(text) or None if text.isdecimal() else None


def _web(value: Any) -> str | None:
    text = str(value or "").strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    return text if parts.scheme in ("http", "https") and "." in parts.netloc else None


def _today() -> date:
    return datetime.now(_EASTERN).date()


def _count(number: int, thing: str) -> str:
    return f"{number:,} {thing}" if number == 1 else f"{number:,} {thing}s"


# Search words


Word = tuple[str, ...]


def _words(query: str | None) -> tuple[list[Word], tuple[Applicant, ...]]:
    """The words worth searching with their spellings, and the applicants named at the end."""
    text = " ".join(re.findall(r"[a-z0-9]+(?:[.&/-][a-z0-9]+)*", _plain(query or "")))
    applicants: tuple[Applicant, ...] = ()
    if found := _FOR_APPLICANTS.search(text):
        text, applicants = text[: found.start()], _APPLICANT_WORDS[found[1]]
    for spelling, name in _SPELLING_OF.items():
        text = re.sub(rf"\b{spelling}\b", name, text)
    words: list[str] = []
    for word in text.split():
        parts = word.split("-")
        # body-worn and body worn are one search. x-ray, on-demand and EX-26-01 stay whole.
        split = all(len(one) > 1 and one.isalpha() and one not in _FILLERS for one in parts)
        words += parts if split else [word]
    kept = dict.fromkeys(word for word in words if word not in _FILLERS)
    return [_spellings(word) for word in kept], applicants


def _spellings(word: str) -> Word:
    """The publisher matches boxes and box as two words. It joins most other plurals itself."""
    if word in _SPELLINGS:
        return _SPELLINGS[word]
    if found := re.fullmatch(r"(\w+(?:x|ch|sh|ss))(?:es)?", word):
        return found[1], f"{found[1]}es"
    return (word, word.replace("-", " ")) if "-" in word else (word,)


def _names(words: Iterable[Word]) -> str:
    return ", ".join(word[0] for word in words)


def _any_of(texts: Iterable[str]) -> str:
    quoted = (f'"{text}"' if re.search(r"[^\w~]", text) else text for text in texts)
    return f"({' OR '.join(quoted)})"


def _joined(words: Sequence[Word]) -> list[list[Word]]:
    """The words, and again with each pair as one. The publisher keeps body-worn as bodyworn."""
    out = [list(words)]
    for at, (one, two) in enumerate(zip(words, words[1:], strict=False)):
        if len(words) <= _MAX_JOINED and (one[0] + two[0]).isalpha():
            out.append([*words[:at], (one[0] + two[0],), *words[at + 2 :]])
    return out


def _all_words(words: Sequence[Word]) -> str:
    ways = [" AND ".join(map(_any_of, way)) for way in _joined(words)]
    return ways[0] if len(ways) == 1 else " OR ".join(f"({way})" for way in ways)


def _phrase(words: Sequence[Word]) -> str:
    return _any_of(" ".join(one) for one in islice(product(*words), 16))


def _pattern(text: str) -> str:
    """A word with its plural. The publisher matches no other ending, so engine is not engineer."""
    if found := re.fullmatch(r"(.+[^aeiou])(?:y|ies)", text):
        return rf"\b{re.escape(found[1])}(?:y|ies)\b"
    single = text[:-1] if len(text) > 3 and re.search(r"[^sui]s$", text) else text
    return rf"\b{re.sub('[ -]', '[ -]', single)}(?:s|es)?\b"


def _patterns(words: Sequence[Word]) -> list[re.Pattern[str]]:
    """One pattern for each word. A word also counts when it is joined to the one beside it."""
    pairs = [one[0] + two[0] for one, two in zip(words, words[1:], strict=False)]
    out = []
    for at, word in enumerate(words):
        texts = [one for one in (*word, *pairs[max(at - 1, 0) : at + 1]) if "~" not in one]
        out.append(re.compile("|".join(map(_pattern, texts)) or "(?!)", re.IGNORECASE))
    return out


def _mention(patterns: Sequence[re.Pattern[str]], text: str) -> str:
    """The part of a text around the words asked for, so a reader sees why the row matched."""
    phrase = re.search(r"\W+".join(f"(?:{one.pattern})" for one in patterns), text, re.IGNORECASE)
    # Without the exact phrase, the rarest of the words says the most.
    places = [[match.start() for match in one.finditer(text)] for one in patterns]
    at = phrase.start() if phrase else min(places, key=len)[0]
    start = text.rfind(" ", 0, max(at - 120, 0)) + 1
    end = text.find(" ", at + 160)
    return ("... " if start else "") + (text[start:end] + " ..." if end > 0 else text[start:])


def _where(words: Sequence[Word], row: Facts, text: str | None, notice: Raw) -> Facts:
    """Where the words were found. The publisher also searches documents and does not say so."""
    if row["matched_on"] == "similar_spelling":
        return {"words_found_in": "not checked, because a similar spelling matched"}
    patterns = _patterns(words)
    places = {
        "description": _line(text) or "",
        "eligibility_text": _line(notice.get("applicantEligibilityDesc")) or "",
        "title": str(row["title"]),
    }
    for place, one in places.items():
        if all(pattern.search(one) for pattern in patterns):
            return {"words_found_in": place, "mention": _mention(patterns, one)}
    here = [any(map(pattern.search, places.values())) for pattern in patterns]
    if all(here):
        return {"words_found_in": "spread over the title and the text"}
    return {
        "words_found_in": "only some of the words were found"
        if row["matched_on"] == "some_words"
        else "likely an attached document",
        "words_in_text": [word[0] for word, found in zip(words, here, strict=True) if found],
        "words_not_in_text": [
            word[0] for word, found in zip(words, here, strict=True) if not found
        ],
    }


# Agencies


def _agency_words(name: str) -> frozenset[str]:
    words = re.findall(r"[a-z0-9]+", _plain(name).replace(".", "").replace("'", ""))
    return frozenset(words) - _AGENCY_FILLERS


@dataclass(frozen=True, slots=True)
class _Agency:
    code: str
    name: str
    department: str

    @property
    def words(self) -> frozenset[str]:
        return _agency_words(self.name)

    @property
    def is_department(self) -> bool:
        return "-" not in self.code

    @property
    def first_words(self) -> frozenset[str]:
        """The parent in a name such as Department of Energy - Office of Science."""
        return _agency_words(self.name.split(" - ")[0])

    @property
    def above(self) -> frozenset[str]:
        return _agency_words(f"{self.department} {self.code.split('-')[0]}")

    @property
    def parts(self) -> frozenset[str]:
        """The pieces of a code. Some end in a digit, such as HHS-NIH11."""
        return frozenset(part.rstrip("0123456789") for part in _plain(self.code).split("-")[1:])


def _agencies(data: Raw) -> list[_Agency]:
    out = []
    for top in data["agencies"]:
        name = str(top["label"]).strip()
        out.append(_Agency(str(top["value"]), name, name))
        for sub in top["subAgencyOptions"]:
            if sub["value"] != top["value"]:
                out.append(_Agency(str(sub["value"]), str(sub["label"]).strip(), name))
    return out


def _find_agencies(agencies: Sequence[_Agency], asked: str) -> list[_Agency]:
    """The agencies a person means. An agency can sit under several codes, so all are taken."""
    plain = " ".join(re.findall(r"[a-z0-9-]+", _plain(asked).replace(".", "").replace("'", "")))
    plain = plain.removeprefix("the ")
    codes = _AGENCY_ALIASES.get(plain) or [a.code for a in agencies if _spaced(a.code) == plain]
    if exact := [one for one in agencies if one.code in codes]:
        return exact
    vocabulary = {word for one in agencies for word in one.words}
    words = _agency_words(plain)
    close = frozenset((get_close_matches(w, vocabulary, 1, 0.8) or [w])[0] for w in words)
    for wanted in dict.fromkeys((words, close)):
        if not wanted:
            continue
        for found in (
            [a for a in agencies if a.is_department and wanted in (a.words, a.first_words)],
            [a for a in agencies if wanted <= a.words or (len(wanted) == 1 and wanted <= a.parts)],
            [a for a in agencies if wanted <= a.words | a.above],
        ):
            if found:
                return found
    return []


def _spaced(code: str) -> str:
    return " ".join(_plain(code).split())


def _agency_filter(found: Sequence[_Agency]) -> tuple[str, list[str]]:
    """The filter for these agencies and all below them, with the names it covers.

    A list of codes that is too long comes back empty without an error, so this sends the top code
    and a wildcard. A code with a space is ignored unless the space is a wildcard too.
    """
    codes = {one.code for one in found}
    top = [one for one in found if not any(one.code.startswith(f"{code}-") for code in codes)]
    sent = [one.code.replace(" ", "?") for one in top]
    return "|".join(f"{code}|{code}-*" for code in sent), list(dict.fromkeys(a.name for a in top))


# One opportunity


def _contact(notice: Raw) -> Facts | None:
    """The agency contact. Words typed in place of a phone or email are kept beside it."""
    name = (_text(notice.get("agencyContactName")) or "").split("\n")
    phone, email = _line(notice.get("agencyContactPhone")), _line(notice.get("agencyContactEmail"))
    digits = re.sub(r"\D", "", phone or "")
    out: Facts = {
        "name": name[0] or None,
        "title": " ".join(part for part in name[1:] if part) or None,
        "phone": phone if len(digits) >= 7 and len(set(digits)) > 1 else None,
        "email": email if email and _EMAIL.fullmatch(email) else None,
        "more": _line(notice.get("agencyContactDesc")),
    }
    for key, text in (("phone", phone), ("email", email)):
        if text and not out[key]:
            out[f"{key}_as_published"] = text
    if out["more"] in (out["name"], out["email"]):
        out["more"] = None
    out = {key: value for key, value in out.items() if value}
    return {**out, "label": _CONTACT_LABEL} if out else None


def _labels(items: Any) -> list[str]:
    names = [_line(item.get("description")) or "" for item in items or []]
    return [name.split(" (see text field")[0] for name in names if name]


def _notice(record: Raw) -> Raw:
    """The part of a record that is in force. A posted opportunity may still hold its forecast."""
    first, second = record.get("synopsis"), record.get("forecast")
    if record.get("docType") == "forecast":
        first, second = second, first
    return cast(Raw, first or second or {})


def _money(notice: Raw) -> Facts:
    return {
        "total_funding": _number(notice.get("estimatedFunding")),
        "award_ceiling": _number(notice.get("awardCeiling")),
        "award_floor": _number(notice.get("awardFloor")),
        "expected_awards": _number(notice.get("numberOfAwards")),
    }


def _details(record: Raw) -> Facts:
    """The fields that the search reply does not have."""
    notice = _notice(record)
    applicants = [
        _APPLICANT_LABELS.get(str(item.get("id"))) or _line(item.get("description"))
        for item in notice.get("applicantTypes") or []
    ]
    money = _money(notice)
    top = notice.get("topAgencyDetails") or record.get("topAgencyDetails") or {}
    out: Facts = {
        "department": _line(top.get("agencyName")),
        **money,
        "cost_sharing_required": notice.get("costSharing"),
        "funding_types": [*_labels(notice.get("fundingInstruments"))],
        "categories": [*_labels(notice.get("fundingActivityCategories"))],
        "who_can_apply": [one for one in applicants if one],
        "eligibility_text": _text(notice.get("applicantEligibilityDesc")),
        "deadline_text": _line(notice.get("responseDateDesc"))
        or _line(notice.get("estApplicationResponseDateDesc")),
        "contact": _contact(notice),
        "announcement_url": _web(notice.get("fundingDescLinkUrl")),
        "last_updated": _day(notice.get("lastUpdatedDate") or notice.get("createTimeStamp")),
    }
    if any(re.fullmatch(r"9{7,}", str(amount)) for amount in money.values()):
        out["amount_warning"] = "An amount of all nines stands for no stated limit."
    if record.get("docType") == "forecast":
        expected = {
            "expected_posting": _day(notice.get("estSynopsisPostingDate")),
            "expected_deadline": _day(notice.get("estApplicationResponseDate")),
            "expected_award_date": _day(notice.get("estAwardDate")),
            "expected_start": _day(notice.get("estProjectStartDate")),
            "fiscal_year": _number(notice.get("fiscalYear")),
        }
        out |= cast(Facts, expected)
        due = expected["expected_deadline"] or expected["expected_posting"]
        if record.get("ost") == "FORECASTED" and isinstance(due, str) and due < str(_today()):
            out["forecast_warning"] = "The expected dates have passed. Ask if it is still planned."
    return out


def _hit_row(hit: Raw) -> Facts:
    return {
        "opportunity_id": str(hit["id"]),
        "number": _line(hit.get("number")),
        "title": _line(hit.get("title")),
        "status": _STATUS_NAMES.get(str(hit.get("oppStatus")), _line(hit.get("oppStatus"))),
        "agency": _line(hit.get("agency")),
        "agency_code": _line(hit.get("agencyCode")),
        "posted": _day(hit.get("openDate")),
        "deadline": _day(hit.get("closeDate")),
        "assistance_listings": [str(one) for one in hit.get("cfdaList") or []],
        "url": f"{_PAGE}/{hit['id']}",
    }


def _full_row(record: Raw) -> Facts:
    """Everything useful in a full record. Staff login names and internal IDs are left out."""
    notice = _notice(record)
    agency = notice.get("agencyDetails") or record.get("agencyDetails") or {}
    deadline = _day(notice.get("responseDate"))
    first_deadline = _day(record.get("originalDueDate"))
    first_text = _line(record.get("originalDueDateDesc"))
    status = str(record.get("ost") or "").casefold()
    details = _details(record)
    row: Facts = {
        "opportunity_id": str(record["id"]),
        "number": _line(record.get("opportunityNumber")),
        "title": _line(record.get("opportunityTitle")),
        "status": _STATUS_NAMES.get(status, status),
        "agency": _line(agency.get("agencyName")),
        "agency_code": _line(record.get("owningAgencyCode")),
        "posted": _day(notice.get("postingDate")),
        "deadline": deadline,
        "first_deadline": first_deadline if first_deadline != deadline else None,
        "first_deadline_text": first_text if first_text != details["deadline_text"] else None,
        "archive_date": _day(notice.get("archiveDate")),
        "url": f"{_PAGE}/{record['id']}",
        **details,
        "award_basis": _line((record.get("opportunityCategory") or {}).get("description")),
        "award_basis_text": _line(record.get("opportunityCategoryExplanation")),
        "category_text": _line(notice.get("fundingActivityCategoryDesc")),
        "description": _text(notice.get("synopsisDesc") or notice.get("forecastDesc")),
        "announcement_label": _line(notice.get("fundingDescLinkDesc")),
        "latest_change": _line(notice.get("modComments") or record.get("modifiedComments")),
    }
    row["assistance_listings"] = [
        {"number": one["cfdaNumber"], "program": _line(one.get("programTitle"))}
        for one in record.get("cfdas") or []
        if one.get("cfdaNumber")
    ]
    row["documents"] = [
        {
            "folder": _line(folder.get("folderName")),
            "name": _line(file.get("fileName")),
            "description": _line(file.get("fileDescription")),
            "file_type": _line(file.get("mimeType")),
            "bytes": file.get("fileLobSize"),
            "added": _day(file.get("createdDate")),
        }
        for folder in record.get("synopsisAttachmentFolders") or []
        for file in folder.get("synopsisAttachments") or []
    ]
    row["links"] = [
        {"url": _web(one.get("docUrl")), "description": _line(one.get("description"))}
        for one in record.get("synopsisDocumentURLs") or []
        if _web(one.get("docUrl"))
    ]
    row["document_changes"] = [
        {
            "date": _day((one.get("id") or {}).get("commentsDate")),
            "text": _line(one.get("changeComments")),
        }
        for one in record.get("synAttChangeComments") or []
    ]
    row["application_packages"] = [
        {
            "package_id": _line(one.get("packageId")),
            "open": is_open,
            "title": _line(one.get("competitionTitle")),
            "opens": _day(one.get("openingDate")),
            "closes": _day(one.get("closingDate")),
            "days_of_grace": one.get("gracePeriod"),
            "applications_expected": _number(one.get("expectedApplicationCount")),
            "contact": _line(one.get("contactInfo")),
            "contact_label": _CONTACT_LABEL if one.get("contactInfo") else None,
        }
        for key, is_open in (("opportunityPkgs", True), ("closedOpportunityPkgs", False))
        for one in record.get(key) or []
    ]
    row["related_opportunities"] = [
        {
            "opportunity_id": str(one.get("opportunityId")),
            "number": _line(one.get("opportunityNum")),
            "title": _line(one.get("opportunityTitle")),
            "posted": _day(one.get("postedDate")),
            "deadline": _day(one.get("closeDate")),
            "comment": _line(one.get("comments")),
        }
        for one in record.get("relatedOpps") or []
    ]
    row["earlier_versions"] = [
        {
            "revision": one.get("revision"),
            "saved": _day(old.get("lastUpdatedDate") or old.get("createTimeStamp")),
            "kind": "forecast" if one.get("forecast") and not one.get("synopsis") else "notice",
            "deadline": _day(old.get("responseDate") or old.get("estApplicationResponseDate")),
            **_money(old),
            "change": _line(old.get("modComments")),
        }
        for one in record.get("opportunityHistoryDetails") or []
        if (old := one.get("synopsis") or one.get("forecast"))
    ]
    return row


def _document(row: Facts, text: str | None) -> Document:
    def when(key: str) -> datetime | None:
        value = row.get(key)
        return datetime.fromisoformat(value).replace(tzinfo=UTC) if isinstance(value, str) else None

    number = {"opportunity_number": str(row["number"])} if row["number"] else {}
    return Document(
        id=f"grants-gov:opportunity:{row['opportunity_id']}",
        provider="grants-gov",
        title=str(row["title"] or row["number"]),
        summary=_line(text, 400),
        url=str(row["url"]),
        identifiers={"opportunity_id": str(row["opportunity_id"]), **number},
        labels=[str(row["status"])],
        published_at=when("posted"),
        updated_at=when("last_updated"),
        document_type="federal grant opportunity",
        content=text,
        attributes={key: value for key, value in row.items() if key != "description"},
    )


@dataclass(slots=True)
class _Found:
    """The matching rows of a search in order, with what a reader should know about them."""

    hits: list[Raw]
    words: list[Word]
    matched_on: dict[str, str]
    by_status: dict[str, int]
    total: int | None
    # The list was read from this row on. Whole is false when wanted rows may lie past its end.
    start: int
    whole: bool
    notes: list[str]
    listed: set[str] | None = None


class FederalGrantsAdapter(SourceAdapter):
    provider_id = "grants-gov"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._memory = Memory(86_400)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Grants.gov funding opportunities",
            description=(
                "Federal grants that are open, planned, closed or archived, with who may apply, "
                "amounts, deadlines and the agency contact. For money already awarded, use "
                "usaspending."
            ),
            homepage="https://www.grants.gov",
            license=_LICENSE,
            attribution="Grants.gov, U.S. Department of Health and Human Services",
            capabilities=(
                CapabilityDescriptor(
                    id="opportunities.search",
                    summary=(
                        "Which federal grants will pay for school buses, cybersecurity, water "
                        "pipes or police equipment? See who can apply, how much money there is, "
                        "the deadline, the agency contact and what is planned."
                    ),
                    input_model=OpportunitySearch,
                ),
                CapabilityDescriptor(
                    id="opportunities.get",
                    summary=(
                        "What does this federal grant pay for, who can apply, how much is there "
                        "and whom do I call? Get the full text, contacts, documents and changes "
                        "for one opportunity number or ID."
                    ),
                    input_model=OpportunityGet,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"opportunities.search", "opportunities.get"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, OpportunitySearch):
            return await self._search(options)
        return await self._get(cast(OpportunityGet, options))

    # Requests

    async def _call(self, name: str, body: dict[str, JsonValue]) -> Raw:
        result = await self._http.post_json(f"{_API}/{name}", allowed_hosts=_HOSTS, json_body=body)
        ensure_success(result, provider="Grants.gov")
        reply = cast(Raw, result.json())
        data = reply.get("data") if isinstance(reply, dict) else None
        if not isinstance(data, dict) or reply.get("errorcode") != 0:
            raise UpstreamError("Grants.gov sent a reply without data. Try again later.")
        return cast(Raw, data)

    async def _hits(self, body: dict[str, JsonValue], rows: int) -> Raw:
        data = await self._call("search2", {**body, "rows": rows})
        if data.get("errorMsgs") or not isinstance(data.get("oppHits"), list):
            raise UpstreamError("Grants.gov could not run this search. Try again later.")
        if not data.get("oppStatusOptions"):
            # A true zero still counts each status.
            raise InvalidOptions(
                "Grants.gov did not run a search this long. Use fewer words, or name one agency."
            )
        return data

    async def _read(self, body: dict[str, JsonValue], last: date | None = None) -> Raw:
        """The rows of a search. ``start`` is the first row read.

        A list newest deadline first can be longer than one reply. Then this finds the row where the
        deadlines reach the last day asked for, and reads from there.
        """
        low = high = 0
        if last:
            count = int((await self._hits(body, rows=0))["hitCount"])
            high = count if count > _MAX_ROWS else 0
        while high - low > _MAX_ROWS // 10:
            places = [low + (high - low) * part // 9 for part in range(1, 9)]
            replies = await asyncio.gather(
                *(self._hits(body | {"startRecordNum": place}, rows=1) for place in places)
            )
            for place, reply in zip(places, replies, strict=True):
                if any((_day(hit.get("closeDate")) or "") > str(last) for hit in reply["oppHits"]):
                    low = place
                else:
                    high = place
                    break
        return {**await self._hits(body | {"startRecordNum": low}, _MAX_ROWS), "start": low}

    async def _record(self, opportunity_id: str) -> Raw | None:
        data = await self._call("fetchOpportunity", {"opportunityId": int(opportunity_id)})
        if data.get("id") and _notice(data):
            return data
        if "opportunityPkgs" in data:
            return None  # An unknown ID gets an empty record.
        raise UpstreamError("Grants.gov could not read this opportunity. Try again later.")

    async def _agency_list(self) -> list[_Agency]:
        async def load() -> list[_Agency]:
            return _agencies(await self._hits({"oppStatuses": "|".join(_STATUS_NAMES)}, rows=0))

        return await self._memory.remember("agencies", load)

    # opportunities.search

    async def _filters(
        self, options: OpportunitySearch, applicants: Sequence[Applicant], notes: list[str]
    ) -> dict[str, JsonValue]:
        body: dict[str, JsonValue] = {
            "oppStatuses": "|".join(_STATUSES[one] for one in dict.fromkeys(options.status)),
            "fundingCategories": "|".join(_CATEGORIES[one] for one in options.category),
            "fundingInstruments": "|".join(_FUNDING_TYPES[one] for one in options.funding_type),
            "cfda": (options.assistance_listing or "").upper(),
        }
        if applicants:
            codes = [code for one in applicants for code in _APPLICANTS[one]]
            see_text = [] if options.listed_only else [_SEE_TEXT]
            body["eligibilities"] = "|".join([*codes, _ANYONE, *see_text])
        if options.agency:
            agencies = await self._agency_list()
            found = _find_agencies(agencies, options.agency)
            if not found:
                near = get_close_matches(options.agency, [one.name for one in agencies], 3, 0.7)
                raise InvalidOptions(
                    f"Grants.gov lists no agency like {options.agency}. "
                    + (f"Did you mean {' or '.join(near)}? " if near else "")
                    + "Use the name of its parent department, such as Department of Commerce.",
                    details={"departments": [*sorted({one.department for one in agencies})]},
                )
            body["agencies"], names = _agency_filter(found)
            extra = f" and {len(names) - 5} more" if len(names) > 5 else ""
            notes.append(f"Agencies searched are {', '.join(names[:5])}{extra}.")
        return body

    async def _find(self, options: OpportunitySearch) -> _Found:
        words, named = _words(options.query)
        notes: list[str] = []
        applicants = options.who_can_apply or named
        if named and not options.who_can_apply:
            notes.append(f"The question was read as who_can_apply {', '.join(named)}.")
        if options.query and not words:
            notes.append("The query has no words to search for, so they did not narrow the list.")
        sort = options.sort or ("best_match" if words else "closing_soon")
        first, last = options.closes_from, options.closes_to
        if options.closing_within_days is not None:
            first, last = _today(), _today() + timedelta(days=options.closing_within_days)
        body = await self._filters(options, applicants, notes)
        body["sortBy"] = _SERVER_SORT[sort]
        if first or last:
            body["sortBy"] = _SERVER_SORT["closing_soon"]
        elif options.posted_within_days is not None:
            body["sortBy"] = _SERVER_SORT["newest"]
        found = await self._match(body, words, last, notes)
        if applicants:
            found.listed = set(found.matched_on)
            if not options.listed_only and found.hits:
                codes = str(body["eligibilities"]).removesuffix(f"|{_SEE_TEXT}")
                listed = await self._read(body | {"eligibilities": codes}, last)
                found.listed = {str(hit["id"]) for hit in listed["oppHits"]}
        self._keep_dates(options, first, last, found)
        self._order(sort, found)
        return found

    async def _match(
        self,
        body: dict[str, JsonValue],
        words: list[Word],
        last: date | None,
        notes: list[str],
    ) -> _Found:
        """Rows with all the words, or the nearest thing with a note that says so.

        The keyword that found them stays in ``body`` for the next request.
        """

        async def search() -> tuple[Raw, set[str]]:
            if not words:
                return await self._read(body, last), set()
            body["keyword"] = _all_words(words)
            asked = [self._read(dict(body), last)]
            if len(words) > 1 and "~" not in str(words):
                asked.append(self._read(body | {"keyword": _phrase(words)}, last))
            data, *rest = await asyncio.gather(*asked)
            return data, {str(hit["id"]) for one in rest for hit in one["oppHits"]}

        data, phrases = await search()
        if words and data["hitCount"] < _FEW:
            spelled = await asyncio.gather(*map(self._respell, words))
            changed = [(old, new) for old, new in zip(words, spelled, strict=True) if old != new]
            if changed:
                words = [*spelled]
                added = _names(new for _, new in changed).replace("~", " in similar spellings")
                notes.append(
                    f"Hardly any notice has {_names(old for old, _ in changed)}. The search also "
                    f"took {added}."
                )
                data, phrases = await search()
        how = "similar_spelling" if any("~" in "".join(word) for word in words) else "all_words"
        if words:
            notes.append(f"Words searched are {_names(words).replace('~', '')}.")
        if len(words) > 1 and not any(_by_status(data).values()):
            loose = body | {"keyword": " OR ".join(map(_any_of, words))}
            some = await self._read(loose, last)
            if some["oppHits"]:
                data, how = some, "some_words"
                body["keyword"] = loose["keyword"]
                notes.insert(
                    0,
                    "Nothing of any status has all the words and fits the other filters. These "
                    "rows have only some of the words, so check each one.",
                )
        patterns = _patterns(words)
        matched_on = {}
        for hit in data["oppHits"]:
            key = str(hit["id"])
            title = _line(hit.get("title")) or ""
            in_title = bool(words) and all(one.search(title) for one in patterns)
            matched_on[key] = (
                "title" if in_title else "exact_phrase" if key in phrases else how if words else ""
            )
        total, start = int(data["hitCount"]), int(data["start"])
        return _Found(
            hits=data["oppHits"],
            words=words,
            matched_on=matched_on,
            by_status=_by_status(data),
            total=total,
            start=start,
            whole=start + len(data["oppHits"]) >= total,
            notes=notes,
        )

    async def _respell(self, word: Word) -> Word:
        """Add the usual spelling of a word that hardly any notice has, or leave it as it is."""
        typed = word[0]
        if len(typed) < 4 or not typed.isalpha():
            return word
        every: dict[str, JsonValue] = {"oppStatuses": "|".join(_STATUS_NAMES)}
        exact, near = await asyncio.gather(
            self._hits(every | {"keyword": _any_of(word)}, rows=0),
            self._hits(every | {"keyword": f"{typed}~"}, rows=1_000),
        )
        rare, common = int(exact["hitCount"]), int(near["hitCount"])
        if rare > 50 or common < 20 * (rare + 1):
            return word
        titles = (_plain(_line(hit.get("title")) or "") for hit in near["oppHits"])
        seen = Counter(one for title in titles for one in set(re.findall(r"[a-z]+", title)))
        usual = [one for one, times in seen.items() if times > 1 and one[0] == typed[0]]
        if found := get_close_matches(typed, usual, 1, 0.8):
            return (*_spellings(found[0]), typed) if found[0] != typed else word
        # A short word is close to too many others.
        return (f"{typed}~",) if len(typed) > 5 and common >= 100 * (rare + 1) else word

    @staticmethod
    def _keep_dates(
        options: OpportunitySearch, first: date | None, last: date | None, found: _Found
    ) -> None:
        """Apply the date filters, which the publisher does not offer."""
        read, days, notes = len(found.hits), options.posted_within_days, found.notes
        since = str(_today() - timedelta(days=days)) if days is not None else ""
        end = found.hits[-1] if found.hits else {}
        if first or last:
            low, high = str(first or date.min), str(last or date.max)
            # The list runs from the newest deadline to the oldest, then the rows without one.
            found.whole = found.whole or (_day(end.get("closeDate")) or "") < low
            dated = [(hit, _day(hit.get("closeDate"))) for hit in found.hits]
            found.hits = [hit for hit, day in dated if day and low <= day <= high]
            notes.append("Rows with no published deadline are left out.")
            if "forecasted" in options.status and found.by_status["forecasted"]:
                notes.append(
                    f"That includes {_count(found.by_status['forecasted'], 'forecast')}. Search "
                    "results do not carry their expected deadline. A search for forecasts without "
                    "a date filter shows it as expected_deadline."
                )
        elif since:
            found.whole = found.whole or (_day(end.get("openDate")) or "") < since
        if since:
            found.hits = [hit for hit in found.hits if (_day(hit.get("openDate")) or "") >= since]
        if not found.whole:
            notes.insert(
                0,
                f"Only {read:,} of {found.total or 0:,} matches were read, so rows may be missing. "
                "Add words, an agency, a category or a shorter date range to reach the rest.",
            )
        if first or last or since:
            found.total = len(found.hits) if found.whole else None
            notes.append("matches_by_status counts rows before the date filter.")

    @staticmethod
    def _order(sort: Sort, found: _Found) -> None:
        today, old = str(_today()), str(_today() - _OLD_FORECAST)

        def posted(hit: Raw) -> str:
            return _day(hit.get("openDate")) or ""

        def closes(hit: Raw) -> str:
            return _day(hit.get("closeDate")) or ""

        if sort == "newest":
            found.hits.sort(key=posted, reverse=True)
        elif sort == "closing_soon":
            # Next deadline first, then those with none by posted date, then the ones that passed.
            found.hits.sort(key=posted, reverse=True)
            found.hits.sort(key=closes, reverse=True)
            found.hits.sort(key=lambda hit: closes(hit) if closes(hit) >= today else "9999")
            found.hits.sort(key=lambda hit: bool(closes(hit)) and closes(hit) < today)
        else:
            listed = found.listed
            found.hits.sort(
                key=lambda hit: (
                    # A forecast left up for over two years rarely opens.
                    hit.get("oppStatus") == "forecasted" and posted(hit) < old,
                    _MATCHED_ON.index(found.matched_on[str(hit["id"])] or "all_words"),
                    listed is not None and str(hit["id"]) not in listed,
                )
            )

    async def _search(self, options: OpportunitySearch) -> AdapterResult:
        found = await self._find(options)
        rows: list[Facts] = []
        texts: list[str | None] = []
        failed = without_amount = 0
        at = options.offset
        last = len(found.hits)
        if options.by_amount:
            last = min(last, at + _MAX_CHECKED)
        step = _BATCH if options.by_amount else options.limit
        while at < last and len(rows) < options.limit:
            hits = found.hits[at : min(at + step, last)]
            records = await self._records(hits, options)
            for hit, record in zip(hits, records, strict=True):
                if len(rows) == options.limit:
                    break
                at += 1
                needs = options.details or options.by_amount
                failed += needs and record is None
                row = self._row(hit, found)
                text = None
                if record:
                    notice = _notice(record)
                    keep = _amount_fits(options, notice)
                    without_amount += keep is None
                    if not keep:
                        continue
                    text = _text(notice.get("synopsisDesc") or notice.get("forecastDesc"))
                    row |= _details(record)
                    row["eligibility_text"] = _line(row["eligibility_text"], 300)
                    row["summary"] = _line(text, 400)
                    if found.words:
                        row |= _where(found.words, row, text, notice)
                elif options.by_amount:
                    continue
                rows.append(row)
                texts.append(text)
        total = None if options.by_amount else found.total
        checked = at - min(options.offset, at) - failed
        tested_all = options.by_amount and not options.offset and at >= len(found.hits)
        if tested_all and found.whole and not failed:
            total = len(rows)
        more = at < len(found.hits)
        notes = found.notes
        if options.by_amount:
            notes.insert(
                0,
                f"Search results carry no amounts, so {checked:,} of "
                f"{_count(len(found.hits), 'candidate')} were opened to test them, starting at "
                f"offset {options.offset}. {without_amount:,} state no such amount and were left "
                "out." + (" Use next_offset to test more." if more else ""),
            )
        if failed:
            notes.insert(0, f"Details of {_count(failed, 'row')} could not be read. Try again.")
        if not rows:
            notes.insert(0, self._why_empty(options, found))
        if found.listed is not None:
            unsure = sum(str(hit["id"]) not in found.listed for hit in found.hits)
            if unsure:
                notes.append(
                    f"{unsure:,} of {len(found.hits):,} matches name no applicant type you asked "
                    "for and explain eligibility in their text. They are marked see_text."
                )
        urls = [f"{_API}/search2"]
        if options.details or options.by_amount:
            urls.append(f"{_API}/fetchOpportunity")
        data: Facts = {
            "opportunities": [*rows],
            "count": len(rows),
            "total": total,
            "next_offset": at if more else None,
            "matches_by_status": cast(JsonValue, found.by_status),
            "note": " ".join([*notes, _SEARCH_NOTE]),
        }
        return AdapterResult(
            data=data,
            primitives=[_document(row, text) for row, text in zip(rows, texts, strict=True)],
            source_urls=urls,
            page=Page(total=total, next_cursor=str(at) if more else None),
            cache_ttl_seconds=0 if failed else _CACHE_SECONDS,
        )

    async def _records(self, hits: Sequence[Raw], options: OpportunitySearch) -> list[Raw | None]:
        """Open each row. One that fails is None. A test of the amount needs one that opens."""
        if not (options.details or options.by_amount):
            return [None] * len(hits)
        replies = await asyncio.gather(
            *(self._record(str(hit["id"])) for hit in hits), return_exceptions=True
        )
        errors = [reply for reply in replies if isinstance(reply, BaseException)]
        for error in errors:
            if not isinstance(error, UpstreamError):
                raise error
            if options.by_amount and len(errors) == len(replies):
                raise error
            note_unread(errors=[error])
        return [None if isinstance(reply, BaseException) else reply for reply in replies]

    @staticmethod
    def _row(hit: Raw, found: _Found) -> Facts:
        row = _hit_row(hit)
        key = str(hit["id"])
        if found.matched_on[key]:
            row["matched_on"] = found.matched_on[key]
        if found.listed is not None:
            row["applicant_match"] = "listed" if key in found.listed else "see_text"
        return row

    @staticmethod
    def _why_empty(options: OpportunitySearch, found: _Found) -> str:
        if found.hits and options.offset >= len(found.hits):
            return f"The offset is past the last of {_count(len(found.hits), 'row')}."
        if found.hits:
            return "None of the opportunities tested has a stated amount that fits."
        if found.matched_on:
            if not found.whole:
                return f"None of the {len(found.matched_on):,} rows read has a date that fits."
            fit = _count(sum(found.by_status[one] for one in set(options.status)), "row")
            return f"{fit} fit the other filters, but none has a date that fits."
        elsewhere = {
            name: count
            for name, count in found.by_status.items()
            if count and name not in options.status
        }
        if elsewhere:
            listed = ", ".join(f"{count:,} {name}" for name, count in elsewhere.items())
            return (
                f"Nothing {' or '.join(options.status)} fits. The same search finds {listed}. Set "
                "status to see them."
            )
        return "Nothing of any status fits. Use fewer or broader words, or drop a filter."

    # opportunities.get

    async def _get(self, options: OpportunityGet) -> AdapterResult:
        notes: list[str] = []
        opportunity_id = options.opportunity_id or await self._id_of(str(options.number), notes)
        record = await self._record(opportunity_id)
        if record is None:
            raise ResourceNotFound(f"Grants.gov has no public opportunity with ID {opportunity_id}")
        row = _full_row(record)
        notes.append(_WHERE_AMOUNTS)
        if row["documents"]:
            notes.append("Open the documents from the page in url.")
        if row["earlier_versions"]:
            notes.append("earlier_versions shows what each older version said.")
        return AdapterResult(
            data={"opportunity": row, "note": " ".join(notes)},
            primitives=[_document(row, cast("str | None", row["description"]))],
            source_urls=[f"{_API}/fetchOpportunity", str(row["url"])],
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    async def _id_of(self, number: str, notes: list[str]) -> str:
        """The ID for a number. The publisher matches oppNum exactly, with capitals and hyphens."""
        every: dict[str, JsonValue] = {"oppStatuses": "|".join(_STATUS_NAMES)}
        hyphens = "-".join(number.upper().split())
        bodies = [
            every | {"oppNum": one} for one in dict.fromkeys((number, number.upper(), hyphens))
        ]
        # As a search word it takes any case. EPA-OAR-26 is stored as EPAOAR26.
        words = dict.fromkeys((number.replace('"', " "), _letters(number)))
        bodies += [every | {"keyword": f'"{one}"'} for one in words]
        replies = await asyncio.gather(*(self._hits(body, rows=100) for body in bodies))
        hits = {
            str(hit["id"]): hit
            for reply in replies
            for hit in reply["oppHits"]
            if _letters(str(hit.get("number"))) == _letters(number)
        }
        if not hits:
            raise ResourceNotFound(
                f"Grants.gov has no opportunity numbered {number}. Use opportunities.search with "
                "words from its title."
            )
        order = [*_STATUSES.values()]
        ranked = sorted(hits, key=int, reverse=True)
        ranked.sort(key=lambda key: order.index(hits[key]["oppStatus"]))
        if len(ranked) > 1:
            notes.append(
                f"{len(ranked)} opportunities share this number. The others have the IDs "
                f"{', '.join(ranked[1:10])}."
            )
        return ranked[0]


def _by_status(data: Raw) -> dict[str, int]:
    counts = {str(one["value"]): int(one["count"]) for one in data.get("oppStatusOptions") or []}
    return {name: counts.get(code, 0) for name, code in _STATUSES.items()}


def _amount_fits(options: OpportunitySearch, notice: Raw) -> bool | None:
    """Whether the stated amounts fit. None means that an amount the filter needs is not stated."""
    money = _money(notice)
    ceiling, total = money["award_ceiling"], money["total_funding"]
    if (options.min_award or options.max_award) and not isinstance(ceiling, int):
        return None
    if options.min_total_funding and not isinstance(total, int):
        return None
    award, whole = cast("int | None", ceiling) or 0, cast("int | None", total) or 0
    return (options.min_award or 0) <= award <= (options.max_award or award) and whole >= (
        options.min_total_funding or 0
    )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [FederalGrantsAdapter(settings, http)]
