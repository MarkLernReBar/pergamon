"""Federal contract notices from the daily SAM.gov file, which GSA publishes without a key.

The file holds every active notice, newest posting day first, and is about 230 MB. A search reads
from the top and stops at ``posted_from``. A later search that needs older notices continues from
there. The file has no attachments and no closed or archived notices. An amended notice appears
once for each posting, so searches keep the newest one. A later special notice or presolicitation
never replaces a solicitation.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import marshal
import re
import zlib
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from functools import cache
from importlib import resources
from itertools import takewhile
from typing import Literal, NamedTuple

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Event, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import FilePiece, Memory, read_pieces

HOSTS = ("falextracts.s3.amazonaws.com",)
FILE_URL = (
    "https://falextracts.s3.amazonaws.com/Contract%20Opportunities/datagov/"
    "ContractOpportunitiesFullCSV.csv"
)
_MAX_FILE_BYTES = 600_000_000
# A record is at most about 40 KB. More than this without a record end means a broken file.
_MAX_RECORD_BYTES = 2_000_000
_CHECK_VERSION_SECONDS = 600.0
_CACHE_SECONDS = 3_600
_DEFAULT_DAYS = 90
_BLOCK_ROWS = 128
_EXCERPT_CHARS = 300
_PUBLISHER_DESCRIPTION_CHARS = 32_000

# Every column of the file, in its order.
_COLUMNS = tuple(
    (
        "NoticeId|Title|Sol#|Department/Ind.Agency|CGAC|Sub-Tier|FPDS Code|Office|AAC Code|"
        "PostedDate|Type|BaseType|ArchiveType|ArchiveDate|SetASideCode|SetASide|ResponseDeadLine|"
        "NaicsCode|ClassificationCode|PopStreetAddress|PopCity|PopState|PopZip|PopCountry|Active|"
        "AwardNumber|AwardDate|Award$|Awardee|PrimaryContactTitle|PrimaryContactFullname|"
        "PrimaryContactEmail|PrimaryContactPhone|PrimaryContactFax|SecondaryContactTitle|"
        "SecondaryContactFullname|SecondaryContactEmail|SecondaryContactPhone|"
        "SecondaryContactFax|OrganizationType|State|City|ZipCode|CountryCode|AdditionalInfoLink|"
        "Link|Description"
    ).split("|")
)

_DESCRIPTION = _COLUMNS.index("Description")

NoticeType = Literal[
    "solicitation",
    "presolicitation",
    "sources_sought",
    "special_notice",
    "award",
    "justification",
    "modification",
    "surplus_sale",
    "bundling",
]
_TYPES: dict[str, tuple[str, ...]] = {
    "solicitation": ("Solicitation", "Combined Synopsis/Solicitation"),
    "presolicitation": ("Presolicitation",),
    "sources_sought": ("Sources Sought",),
    "special_notice": ("Special Notice",),
    "award": ("Award Notice",),
    "justification": ("Justification", "Justification and Approval (J&A)"),
    "modification": ("Modification/Amendment/Cancel",),
    "surplus_sale": ("Sale of Surplus Property",),
    "bundling": ("Consolidate/(Substantially) Bundle",),
}
# These describe a finished decision. Many share one title and number, one for each winner.
_DECIDED = frozenset((*_TYPES["award"], *_TYPES["justification"]))
_TAKES_NO_BIDS = ("award", "justification", "modification", "bundling")
_NO_BID_LABELS = frozenset(label for kind in _TAKES_NO_BIDS for label in _TYPES[kind])
# How far along a bid is. A newer posting replaces an older one at the same or an earlier stage.
_STAGES = {
    label: stage
    for stage, kinds in enumerate(
        (
            ("special_notice", *_TAKES_NO_BIDS),
            ("sources_sought",),
            ("presolicitation",),
            ("solicitation", "surplus_sale"),
        )
    )
    for kind in kinds
    for label in _TYPES[kind]
}

SetAside = Literal[
    "any",
    "small_business",
    "8a",
    "hubzone",
    "service_disabled_veteran",
    "women_owned",
    "veteran",
    "indian",
    "none",
]
_SET_ASIDES: dict[str, frozenset[str]] = {
    "small_business": frozenset({"SBA", "SBP", "ESB"}),
    "8a": frozenset({"8A", "8AN"}),
    "hubzone": frozenset({"HZC", "HZS"}),
    "service_disabled_veteran": frozenset({"SDVOSBC", "SDVOSBS"}),
    "women_owned": frozenset({"WOSB", "EDWOSB", "WOSBSS", "EDWOSBSS"}),
    "veteran": frozenset({"VSA", "VSS"}),
    "indian": frozenset({"ISBEE", "IEE", "BICiv"}),
    "none": frozenset({"NONE"}),
}

_PLACES = US_STATES | {
    "washington dc": "DC",
    "puerto rico": "PR",
    "guam": "GU",
    "virgin islands": "VI",
    "american samoa": "AS",
    "northern mariana islands": "MP",
    "cnmi": "MP",
    "palau": "PW",
}
_PLACE_CODES = frozenset(_PLACES.values())
_TERRITORIES = {"PRI": "PR", "GUM": "GU", "VIR": "VI", "ASM": "AS", "MNP": "MP", "PLW": "PW"}
_AGENCY_FILLER = frozenset({"of", "the", "and", "us", "u", "s", "united", "states", "for"})
_QUERY_FILLER = frozenset({"of", "the", "and", "for", "in", "a", "an", "to", "at", "on", "or"})

_SET_ASIDE_CODES = frozenset().union(*_SET_ASIDES.values())
_UNREADABLE = "unreadable"
_MARINE_CORPS_NUMBER = re.compile(r"M\d{5}", re.IGNORECASE)
_CODE_PREFIX = re.compile(r"^[a-z0-9]{1,4}--\s*")
# Only the posting date has a space before the time.
_POSTED = re.compile(rb'"(\d{4}-\d{2}-\d{2}) \d{2}:\d{2}:\d{2}"')
_LONGEST_RECORDS = 200_000
_MOST_ODD_CELLS = 20
_CONTACT_CHARS = 500
_MIDNIGHT = re.compile(r"T00:00:00(?:[+-]\d{2}:\d{2})?$")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_EMAIL = re.compile(r"[\w.+'&-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_PLACEHOLDER = re.compile(r"(?:n/?a|none|null|tbd|not applicable|\W*)\.?", re.IGNORECASE)
_NOT_A_NAME = re.compile(
    r"[\d@]|\b(?:solicitation|questions?|see|description|e-?mail|mailbox)\b", re.IGNORECASE
)
_NAME_THEN_PHONE = re.compile(
    r"([^\W\d_][^\d@:;()]*?\s[^\d@:;()]*[^\W\d_]\.?)[\s,]*\(?\d{3}\)?[-. ]?\d{3}[-. ]?\d{4}"
)
_PHONE = re.compile(r"(?<![\d-])\(?\d{3}\)?[-. ]?\d{3}[-. ]?\d{4}(?!\d)")
_FREE_MAIL = re.compile(
    r"@(?:gmail|yahoo|hotmail|outlook|live|msn|aol|icloud|me|proton|protonmail|comcast|verizon|att)"
    r"\.(?:com|net|me)$",
    re.IGNORECASE,
)
_PHONE_LABEL = re.compile(r"(?:dsn|phone|tel|comm|cell|office|fax)\.?$", re.IGNORECASE)
_AMOUNT = re.compile(r"\$?\s*(\d[\d,]*(?:\.\d+)?)")
_CONTROL = {code: " " for code in range(32) if code not in (9, 10, 13)} | {0x19: "'"}
_HIGH = "".join(bytes([code]).decode("cp1252", "ignore") for code in range(0x80, 0xC0))
# Part of the file is UTF-8 inside a Windows-1252 file, so a dash can arrive as three letters.
_DOUBLE_ENCODED = re.compile(f"[\u00c2-\u00df][{_HIGH}]|[\u00e0-\u00ef][{_HIGH}]{{2}}")
# A deadline with no zone counts until it has passed in the last US state to reach it.
_LAST_ZONE = timezone(timedelta(hours=-10))
_ZIP = r"\d{5}(?:-?\d{4})?"
_STATE_AND_ZIP = re.compile(rf"\b([A-Z]{{2}})[.,\s]+({_ZIP})\b")
# After a comma, Washington is mostly the city.
_STATE_NAMES = "|".join(sorted({*_PLACES} - {"washington"}))
_NAMED_STATE = re.compile(
    rf",\s*((?i:{_STATE_NAMES})|{'|'.join(sorted(_PLACE_CODES))})\.?(?=\s*(?:[,|]|\d{{5}}|USA\b|$))"
)
_CURSOR = r"^(\d{1,6})@(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})Z$"
_CURSOR_LIFE = timedelta(days=1)

# The awardee cell runs a name, a street, a city, a state, a ZIP code and a country together.
_STREET_TYPE = (
    r"(?:ST|STREET|AVE|AVENUE|RD|ROAD|DR|DRIVE|BLVD|LN|LANE|CT|COURT|CIR|CIRCLE|WAY|PL|PLACE|PKWY|"
    r"PARKWAY|HWY|HIGHWAY|ROUTE|TER|TERRACE|TRL|TRAIL|LOOP|CV|SQ|PLZ|PLAZA|BROADWAY)\b"
)
# The words in the second group can also be part of a street, such as COMPANY RUN.
_LEGAL_ENDING = re.compile(
    r"(?<=[\s,.&])(?:INC|INCORPORATED|LTD|L\.?\s?L\.?\s?[CP]|L\.?P|PLLC|PLC|PBC|ULC|GMBH|SRL|S\.R\.L|"
    r"S\.P\.A|D\.O\.O|O\.O|K\.K|SIRKETI|(?P<unsure>L\.?C|P\.C|P\.A|LIMITED|CORP|CORPORATION|"
    r"COMPANY|CO|(?:JV|JOINT VENTURE)(?:\s?\d(?=\s|$))?))\b\.?"
    r"(?:\s\([^)\d]*\))?(?!\s+OF\b)",
    re.IGNORECASE,
)
# The country code follows the ZIP code. It is wrong in some cells, such as FLK for Florida.
_COUNTRY = r"\s+(?!INC|LLC|LLP|LTD)[A-Z]{3}"
_ADDRESS_END = re.compile(
    rf"(?:^|[\s,]+)(?:(?P<state>[A-Z]{{2}})[\s,]+)?(?:(?:USA\s+)?(?P<zip>{_ZIP})(?P<country>{_COUNTRY})?|"
    rf"\d{{3,6}}(?P<abroad>{_COUNTRY})|(?P<only>USA|JPN|KOR|TWN|ESP|DEU|ITA|GBR|CAN))$"
)
# Two numbers in a row are the end of the name and then the house number.
_HOUSE_NUMBER = re.compile(
    r"(?:^(?=\d[\d-]*\s|\d\d+[A-Z]\s)|\s)(?:#?\d(?!\d*(?:ST|ND|RD|TH)\b)(?!\d?\s\d+\s)|"
    r"[NSEW]\d+[NSEW]\d|P\.?\s?O\.?\s?BOX\b|(?:VIA|AM|RR|HC)\s)",
    re.IGNORECASE,
)
_STREET = re.compile(
    rf"\s\d\S*(?:\s\S+){{1,4}}?\s{_STREET_TYPE}|\bP\.?\s?O\.?\s?BOX\b", re.IGNORECASE
)
# A house number, a street and its type, with an optional direction and unit.
_CLEAR_STREET = re.compile(
    rf"(\d\S*(?:\s[^\s,]+){{1,4}}?\s(?!ROUTE|HIGHWAY|HWY){_STREET_TYPE}\.?(?:\s[NSEW][EW]?\b)?"
    r"(?:,?\s(?:(?:STE|SUITE|APT|UNIT|RM)\b\.?|FL(?=\s\d{1,2}\s)|#)\s?#?\s?[\w-]+)?"
    r"|P\.?\s?O\.?\s?BOX\s\w+),?(?:\s(.*))?",
    re.IGNORECASE,
)
_UNCLEAR_CITY = re.compile(rf"\d|\b{_STREET_TYPE}|^(?:NORTH|SOUTH|EAST|WEST)\b", re.IGNORECASE)
_ORGANIZATION = re.compile(
    r"\b(?:UNIVERSITY|COLLEGE|INSTITUTE|ACADEMY|SOCIETY|ASSOCIATION|ASSOCIATES|DEPARTMENT|CENTER|"
    r"GROUP|COMPANIES|INDUSTRIES|SERVICES|SYSTEMS|SOLUTIONS|TECHNOLOGIES|CONSTRUCTION|"
    r"CONSULTING|ENGINEERS|MANAGEMENT)\b",
    re.IGNORECASE,
)
_CITY = r"[A-Z][a-z][\w.'-]*(?:\s[A-Z][a-z][\w.'-]*)*"
_CAPITALS_THEN_CITY = re.compile(rf"((?:(?![A-Z][a-z])\S+\s)+(?![A-Z][a-z])\S+)\s({_CITY})")


def _now() -> datetime:
    return datetime.now(UTC)


def _parse_cursor(cursor: str) -> tuple[int, datetime]:
    """How many notices to skip, and the time of the first page."""
    found = re.fullmatch(_CURSOR, cursor)
    if found is None:
        raise ValueError("Use next_cursor from page unchanged")
    return int(found[1]), datetime.fromisoformat(f"{found[2]}+00:00")


class NoticeSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=200,
        description=(
            "Words in the notice title or solicitation number, in any order, such as janitorial "
            "services. All must appear. Titles are often terse, so an industry code finds more."
        ),
    )
    search_descriptions: bool = Field(
        default=False,
        description=(
            "Also look for the query words in the full description. Finds more, including "
            "notices that only mention the words in passing."
        ),
    )
    naics: str | None = Field(
        default=None,
        pattern=r"^\d{2,6}$",
        description=(
            "Industry code or its first 2 to 6 digits, such as 561720 for janitorial services, "
            "541512 for computer systems design or 23 for all construction."
        ),
    )
    psc: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9]{1,4}$",
        description=(
            "Product or service code or its first characters, such as S201 for custodial work, "
            "D for IT services or 65 for medical supplies."
        ),
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description=(
            "US state or territory where the work is done, such as TX or Texas. A blank state is "
            "read from the ZIP code. Many notices name neither. The answer counts those."
        ),
    )
    include_no_state: bool = Field(
        default=False,
        description=(
            "With state, also list matching notices that name no state. Check office_state and "
            "the notice itself, because the work may be elsewhere."
        ),
    )
    agency: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the department, agency or office name, such as Veterans Affairs, Coast "
            "Guard or NASA. A department and its agency can be named together."
        ),
    )
    set_aside: SetAside | None = Field(
        default=None,
        description=(
            "Who the bid is reserved for. small_business covers total and partial small-business "
            "set-asides. any covers every program. none means the notice says it has no "
            "set-aside. Many notices leave this blank. The answer counts those."
        ),
    )
    notice_type: NoticeType | None = Field(
        default=None,
        description=(
            "solicitation is a request for bids or quotes. presolicitation is an early warning. "
            "sources_sought is market research before a bid. award names a winner. justification "
            "explains a contract given without full competition."
        ),
    )
    open_only: bool = Field(
        default=True,
        description=(
            "Keep notices whose response deadline is still ahead. Notices without a deadline are "
            "left out and counted. Off by default for award, justification, modification and "
            "bundling, which take no bids."
        ),
    )
    due_before: date | None = Field(
        default=None,
        ge=date(2000, 1, 1),
        le=date(2100, 1, 1),
        description="Latest response deadline to include, as YYYY-MM-DD. That day counts.",
    )
    posted_from: date | None = Field(
        default=None,
        ge=date(2000, 1, 1),
        le=date(2100, 1, 1),
        description=(
            "Earliest posting date to include, as YYYY-MM-DD. The default is 90 days ago. Some "
            "older notices are still open. Use 2008-01-01 to search the whole file, which takes "
            "longer the first time."
        ),
    )
    include_older_postings: bool = Field(
        default=False,
        description=(
            "Also list earlier postings that a newer one replaced. By default only the newest "
            "posting is listed. A special notice or presolicitation never replaces a solicitation."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="Notices to return.")
    cursor: str | None = Field(
        default=None,
        pattern=_CURSOR,
        description="Use next_cursor from page unchanged. It stays valid for one day.",
    )

    @field_validator("query")
    @classmethod
    def _query_has_words(cls, value: str | None) -> str | None:
        if value is not None and not _word_tests(value):
            raise ValueError("Use at least one word or number in query")
        return value

    @field_validator("agency")
    @classmethod
    def _agency_has_words(cls, value: str | None) -> str | None:
        if value is not None and not _agency_words(value):
            raise ValueError("Name the agency, such as Veterans Affairs")
        return value

    @field_validator("state")
    @classmethod
    def _state_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        plain = " ".join(re.findall(r"[a-z]+", re.sub(r"[.'\u2019\u02bb]", "", value.casefold())))
        plain = re.sub(r"^(?:us |united states |the |state of )+| state$", "", plain)
        code = _PLACES.get(plain)
        if code is None and plain.upper() in _PLACES.values():
            code = plain.upper()
        if code is None:
            raise ValueError("Use a US state or territory, such as TX or Texas")
        return code

    @field_validator("cursor")
    @classmethod
    def _cursor_is_recent(cls, value: str | None) -> str | None:
        if value is not None:
            started = _parse_cursor(value)[1]
            if not _now() - _CURSOR_LIFE <= started <= _now():
                raise ValueError("This cursor is out of date. Start again without cursor")
        return value

    @model_validator(mode="after")
    def _narrow(self) -> NoticeSearch:
        if not any(
            (
                self.query,
                self.naics,
                self.psc,
                self.state,
                self.agency,
                self.set_aside,
                self.notice_type,
            )
        ):
            raise ValueError(
                "Add at least one of query, naics, psc, state, agency, set_aside or notice_type"
            )
        if self.search_descriptions and not self.query:
            raise ValueError("search_descriptions needs a query")
        if self.include_no_state and not self.state:
            raise ValueError("include_no_state needs a state")
        if "open_only" not in self.model_fields_set and self.notice_type in _TAKES_NO_BIDS:
            self.open_only = False
        now = _now()
        if (
            self.open_only
            and self.due_before
            and self.due_before < now.astimezone(_LAST_ZONE).date()
        ):
            raise ValueError(
                "due_before is in the past. Set open_only to false to list closed notices"
            )
        # It is already tomorrow in the first time zones.
        if self.posted_from and self.posted_from > (now + timedelta(hours=14)).date():
            raise ValueError("posted_from is in the future")
        return self


class NoticeGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    notice_id: str = Field(
        pattern=r"^[0-9a-fA-F]{32}$",
        description=(
            "The 32-character notice ID from notices.search or from the notice address on sam.gov."
        ),
    )


def _complete_records(data: bytes) -> int:
    """Return where the last complete record ends. ``data`` must start at a record.

    A line break ends a record only outside quotes, which is after an even number of them.
    """
    quotes = data.count(b'"')
    end = len(data)
    while True:
        at = data.rfind(b"\n", 0, end)
        if at < 0:
            return 0
        quotes -= data.count(b'"', at, end)
        if quotes % 2 == 0:
            return at + 1
        end = at


def _last_day(content: bytes) -> str:
    """The last posting day in a piece, read without parsing it."""
    days = _POSTED.findall(content[-_LONGEST_RECORDS:])
    return days[-1].decode() if days else "9999"


def _parse(data: bytes) -> list[list[str]]:
    text = data.decode("cp1252", "replace")
    try:
        return [row for row in csv.reader(io.StringIO(text, newline=""), strict=True) if row]
    except csv.Error as exc:
        raise UpstreamError(f"The SAM.gov file is not a readable CSV: {exc}") from exc


def _tidy(text: str) -> str:
    """The published text with letters repaired that were stored in the wrong encoding."""

    def repair(found: re.Match[str]) -> str:
        try:
            return found[0].encode("cp1252").decode("utf-8")
        except UnicodeError:
            return found[0]

    return _DOUBLE_ENCODED.sub(repair, text).translate(_CONTROL)


def _line(text: str) -> str | None:
    """One clean line, or None for a blank cell."""
    return " ".join(_tidy(text).split()) or None


def _plural(word: str) -> str:
    """Match a word in its singular and plural form, and nothing longer."""
    if len(word) > 3 and word.endswith("ies"):
        return re.escape(word[:-3]) + "(?:y|ies)"
    if len(word) > 4 and word.endswith(("ches", "shes", "sses", "xes")):
        return re.escape(word[:-2]) + "(?:es)?"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return re.escape(word[:-1]) + "s?"
    if len(word) > 3 and re.search("[^aeiou]y$", word):
        return re.escape(word[:-1]) + "(?:y|ies)"
    return re.escape(word) + "(?:e?s)?"


Record = dict[str, str]


class _WordTest(NamedTuple):
    needle: str
    pattern: re.Pattern[str]


def _word_tests(query: str) -> list[_WordTest]:
    tests: dict[str, _WordTest] = {}
    chunks = re.findall(r"[^\W_]+(?:['\u2019&.-][^\W_]+)*", query.lower())
    for chunk in [chunk for chunk in chunks if chunk not in _QUERY_FILLER] or chunks:
        *first, last = re.split(r"['\u2019&.-]", chunk)
        joined = r"[\W_]{0,3}".join([*map(re.escape, first), _plural(last)])
        # A plain substring test is far cheaper, so it runs before the pattern.
        stem = last[:-3] if last.endswith("ies") else last[:-1] if last[-1] in "sy" else last
        needle = max([*first, stem.removesuffix("e")], key=len)
        tests[chunk] = _WordTest(needle, re.compile(rf"(?<![^\W_]){joined}(?![^\W_])"))
    return list(tests.values())


def _has_words(text: str, tests: list[_WordTest]) -> bool:
    return all(test.needle in text for test in tests) and all(
        test.pattern.search(text) for test in tests
    )


def _agency_words(text: str) -> list[str]:
    """The words of an agency name in order, in the singular and without filler."""
    plain = text.lower().replace("u.s.", " ").replace(".", "")
    # State and Air National Guard units are one word, such as MIANG for Michigan.
    plain = re.sub(r"(?<=activity [a-z]{2})ang\b", " ang", plain)
    words = re.findall(r"[^\W_]+", plain)
    words = [word for word in words if word not in _AGENCY_FILLER] or words
    # A shorter word can be an acronym, such as NCIS.
    single = [
        re.sub("ies$", "y", word).removesuffix("s") if len(word) > 4 else word for word in words
    ]
    return " ".join(_names("agency_words").get(word, word) for word in single).split()


@cache
def _names(kind: str) -> dict[str, str]:
    path = resources.files("pergamon.data").joinpath("sam_opportunities_names.json")
    names: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))[kind]
    return names


@cache
def _agency_names() -> list[tuple[str, list[str]]]:
    """Names that people type and the words the file uses instead, the longest first."""
    pairs = [
        (" ".join(_agency_words(name)), [" ".join(_agency_words(each)) for each in used.split(",")])
        for names, used in _names("agency_names").items()
        for name in names.split(",")
    ]
    return sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)


def _agency_test(wanted: str) -> Callable[[str], bool]:
    plain = " ".join(_agency_words(wanted))
    spellings = [plain]
    for name, used in _agency_names():
        spellings = [
            each
            for spelling in spellings
            for each in (
                [f" {spelling} ".replace(f" {name} ", f" {words} ").strip() for words in used]
                if f" {name} " in f" {spelling} "
                else [spelling]
            )
        ]
    # A listed name alone can be words of another office, such as VA for Virginia.
    choices = [spelling.split() for spelling in dict.fromkeys(spellings)]
    if " " in plain and all(name != plain for name, _ in _agency_names()):
        choices.append(plain.split())

    def test(agency: str) -> bool:
        parts = [_agency_words(part) for part in agency.split("|")]
        every = frozenset().union(*parts)
        return any(every.issuperset(words) and _same_department(words, parts) for words in choices)

    return test


def _same_department(words: list[str], parts: list[list[str]]) -> bool:
    """Keep "Department of State" from matching a state office in some other department.

    The file writes DEPT OF DEFENSE or STATE, DEPARTMENT OF.
    """
    beside = {
        near
        for at, word in enumerate(words)
        if word == "department"
        for near in words[max(at - 1, 0) : at + 2]
        if near != "department"
    }
    return not beside or any(
        (part[0] == "department" and part[1:2] and part[1] in beside)
        or (part[-1] == "department" and beside.intersection(part))
        for part in parts
        if part
    )


@dataclass(frozen=True, slots=True)
class _Deadline:
    at: datetime
    ends: datetime
    has_time: bool

    @property
    def closes(self) -> float:
        zoned = self.ends if self.ends.tzinfo else self.ends.replace(tzinfo=_LAST_ZONE)
        return zoned.timestamp()


@cache
def _zip_states() -> dict[str, str]:
    """The state of each three-digit ZIP prefix, and of single ZIP codes that differ from it.

    The state is blank for a code that sources place in two states. Prefix 205 is missing because
    it serves government offices in Washington, Maryland and Virginia.
    """
    states: dict[str, str] = {}
    for state, spans in _names("zip_prefixes").items():
        for span in spans.split():
            first, _, last = span.partition("-")
            for number in range(int(first), int(last or first) + 1):
                states[f"{number:0{len(first)}d}"] = state
    return states


def _zip_state(code: str) -> str | None:
    states = _zip_states()
    return states.get(code[:5], states.get(code[:3])) or None


def _cell(record: Record, name: str) -> str | None:
    """One clean line, or None for a blank cell or a placeholder."""
    text = _line(record[name])
    return None if text is None or _PLACEHOLDER.fullmatch(text) else text


def _work_state(record: Record) -> tuple[str | None, str | None]:
    """The state of the work, and where it comes from when the state cell is blank."""
    state, country = _cell(record, "PopState"), _cell(record, "PopCountry")
    if state:
        return state.upper(), None
    if country in _TERRITORIES:
        return _TERRITORIES[country], "country code"
    # Without a country, a five-digit code from an office abroad can be a foreign one.
    if country != "USA" and (country or record["State"] not in _PLACE_CODES):
        return None, None
    code = record["PopZip"].strip()
    place = "|".join(record[name] for name in ("PopStreetAddress", "PopCity", "PopZip"))
    states = {
        near for near, zip_code in _STATE_AND_ZIP.findall(place) if _zip_state(zip_code) == near
    }
    if re.fullmatch(_ZIP, code) and (state := _zip_state(code)):
        states.add(state)
    # A mistyped ZIP code can lie outside the state that the address names.
    named = {_PLACES.get(name.lower(), name.upper()) for name in _NAMED_STATE.findall(place)}
    if len(states) == 1 and named <= states:
        return states.pop(), "ZIP code"
    return None, None


def _deadline(text: str) -> _Deadline | None:
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    has_time = (at.hour, at.minute, at.second) != (0, 0, 0)
    if has_time:
        return _Deadline(at, at, has_time)
    zoned = at if at.tzinfo else at.replace(tzinfo=_LAST_ZONE)
    return _Deadline(at, zoned + timedelta(days=1, seconds=-1), has_time)


def _is_early(kind: str, due_day: str, posted: str) -> bool:
    """Whether a notice that takes bids has a deadline before its posting date."""
    return kind not in _NO_BID_LABELS and due_day < posted[:10]


class _Row(NamedTuple):
    """What a search tests. The full record stays compressed until it is returned."""

    notice_id: str
    title: str
    posted: str
    closes: float | None
    due_day: str
    naics: str
    psc: str
    state: str
    set_aside: str
    kind: str
    agency: str
    family: tuple[str, str] | None
    block: int
    slot: int


@dataclass
class _Archive:
    """The part of one version of the file that has been read so far."""

    version: str
    pieces: AsyncIterator[FilePiece]
    rows: list[_Row] = field(default_factory=list)
    blocks: list[bytes] = field(default_factory=list)
    ahead: FilePiece | None = None
    ids: dict[str, int] = field(default_factory=dict)
    newest: dict[tuple[tuple[str, str], int], int] = field(default_factory=dict)
    complete: bool = False
    modified: datetime | None = None
    source_url: str = FILE_URL
    _rest: bytes = b""
    _width: int = 0
    _places: tuple[int, ...] = ()
    _words: dict[str, str] = field(default_factory=dict)

    @property
    def oldest_day(self) -> str:
        return self.rows[-1].posted[:10] if self.rows else "9999"

    def covers(self, day: str) -> bool:
        return self.complete or self.oldest_day < day

    def add(self, piece: FilePiece) -> None:
        self.modified = self.modified or piece.modified
        self.source_url = piece.source_url
        last = piece.end >= piece.total
        data = self._rest + piece.content
        end = len(data) if last else _complete_records(data)
        self._rest = data[end:]
        if len(self._rest) > _MAX_RECORD_BYTES + len(piece.content):
            raise UpstreamError("The SAM.gov file has a record that never ends")
        self._keep(_parse(data[:end]))
        if last:
            if not self.rows:
                raise UpstreamError("The SAM.gov file has no notices")
            self.complete = True

    def _keep(self, records: list[list[str]]) -> None:
        if records and not self._places:
            header = [name.removeprefix("\u00ef\u00bb\u00bf").strip('"') for name in records[0]]
            missing = [name for name in _COLUMNS if name not in header]
            if missing:
                raise UpstreamError(f"The SAM.gov file has no column named {', '.join(missing)}")
            self._width = len(header)
            self._places = tuple(header.index(name) for name in _COLUMNS)
            records = records[1:]
        if any(len(cells) != self._width for cells in records):
            raise UpstreamError("The SAM.gov file has a row with a different column count")
        rows = [tuple(cells[place] for place in self._places) for cells in records]
        _check_formats(rows)
        for start in range(0, len(rows), _BLOCK_ROWS):
            block = rows[start : start + _BLOCK_ROWS]
            for slot, values in enumerate(block):
                self._index(dict(zip(_COLUMNS, values, strict=True)), slot)
            self.blocks.append(zlib.compress(marshal.dumps(block), 1))

    def _index(self, record: Record, slot: int) -> None:
        def shared(text: str) -> str:
            return self._words.setdefault(text, text)

        posted = record["PostedDate"]
        if not _DAY.match(posted):
            raise UpstreamError("The SAM.gov file has a posting date that is not a date")
        # Stopping early is only right while the file runs from the newest day to the oldest.
        if posted[:10] > self.oldest_day:
            raise UpstreamError("The SAM.gov file is no longer in order of posting date")
        number = record["Sol#"]
        title = " ".join(f"{record['Title']} {number}".lower().split())
        names = [record[name] for name in ("Department/Ind.Agency", "Sub-Tier", "Office")]
        # Marine Corps offices are listed as Navy ones named COMMANDER. The number shows them.
        if _MARINE_CORPS_NUMBER.match(number):
            names.append("MARINE CORPS")
        agency = shared("|".join(names))
        kind = shared(record["Type"])
        # Some offices post the same notice with and without a product code before the title.
        family = (
            (_CODE_PREFIX.sub("", title), agency)
            if number.strip() and kind not in _DECIDED
            else None
        )
        compact = re.sub(r"[\W_]", "", number.lower())
        if compact != number.lower():
            title = f"{title} {compact}"
        due = _deadline(record["ResponseDeadLine"])
        # A country keeps work abroad apart from work with no known place.
        state = _work_state(record)[0] or _cell(record, "PopCountry") or ""
        index = len(self.rows)
        self.rows.append(
            _Row(
                notice_id=record["NoticeId"].lower(),
                title=title,
                posted=posted,
                closes=due.closes if due else None,
                due_day=shared(due.at.date().isoformat())
                if due
                else record["ResponseDeadLine"].strip() and _UNREADABLE,
                naics=shared(record["NaicsCode"].strip()),
                psc=shared(record["ClassificationCode"].strip().upper()),
                state="" if state == "USA" else shared(state),
                set_aside=shared(_set_aside_code(record["SetASideCode"])),
                kind=kind,
                agency=agency,
                family=family,
                block=len(self.blocks),
                slot=slot,
            )
        )
        self.ids[self.rows[-1].notice_id] = index
        if family is not None:
            key = (family, _STAGES.get(kind, 0))
            held = self.newest.get(key)
            # Within one day the file has no order.
            if held is None or posted > self.rows[held].posted:
                self.newest[key] = index

    def replaced_by(self, index: int) -> int | None:
        """The newest posting of this notice at the same or a later stage, unless it is this one."""
        row = self.rows[index]
        if row.family is None:
            return None
        newest = max(
            (self.rows[held].posted, stage, held)
            for stage in range(_STAGES.get(row.kind, 0), _STAGES["Solicitation"] + 1)
            if (held := self.newest.get((row.family, stage))) is not None
        )[2]
        return None if newest == index else newest

    def _block(self, number: int) -> list[tuple[str, ...]]:
        values: list[tuple[str, ...]] = marshal.loads(zlib.decompress(self.blocks[number]))
        return values

    def record(self, index: int) -> Record:
        row = self.rows[index]
        return dict(zip(_COLUMNS, self._block(row.block)[row.slot], strict=True))

    def with_words(self, indexes: Iterable[int], tests: list[_WordTest]) -> set[int]:
        """Keep the notices whose title and description together hold every word."""
        found: set[int] = set()
        number = -1
        held: list[tuple[str, ...]] = []
        for index in indexes:
            row = self.rows[index]
            if row.block != number:
                number, held = row.block, self._block(row.block)
            if _has_words(f"{row.title}\n{held[row.slot][_DESCRIPTION].lower()}", tests):
                found.add(index)
        return found


def _set_aside_code(text: str) -> str:
    return re.sub(r'[\[\]"\s]', "", text)


_READABLE: dict[str, Callable[[str], object]] = {
    "Type": _STAGES.__contains__,
    "SetASideCode": lambda text: _set_aside_code(text) in _SET_ASIDE_CODES,
    "ResponseDeadLine": _deadline,
    "NaicsCode": str.isdigit,
    "PopState": re.compile(r"[A-Z]{2}(?:-\w+)?|N/A").fullmatch,
}


def _check_formats(rows: list[tuple[str, ...]]) -> None:
    """Fail when a column no longer reads. Its filters would otherwise find nothing."""
    for name, readable in _READABLE.items():
        place = _COLUMNS.index(name)
        cells = Counter(text for row in rows if (text := row[place].strip()))
        odd = sum(count for text, count in cells.items() if not readable(text))
        if odd > max(_MOST_ODD_CELLS, cells.total() // 20):
            raise UpstreamError(f"The SAM.gov file has a new format in its {name} column")


# Why a match is left out, as the note words it.
_LEFT_OUT = {
    "no_state_named": "no state named for the work ({}, set include_no_state to list them)",
    "no_set_aside_stated": "blank set-aside ({})",
    "no_deadline": "no deadline ({})",
    "unreadable_deadline": "unreadable deadline ({})",
    "deadline_before_posting": (
        "deadline before the posting date, which can be a typing error ({}, set open_only to false "
        "to list them)"
    ),
    "two_or_more_reasons": "two or more of state, set-aside and deadline blank or doubtful ({})",
    "words_only_in_description": (
        "words only in the description ({}, set search_descriptions to list them)"
    ),
    "older_postings": "older postings of these notices ({})",
    "only_older_posting_matches": (
        "older postings whose newest posting is closed or does not fit these filters ({}, set "
        "include_older_postings to list them)"
    ),
}


@dataclass
class _Found:
    indexes: list[int]
    left_out: Counter[str]
    agency_known: bool


def _doubts(row: _Row, options: NoticeSearch, now: float) -> list[str] | None:
    """The blank or doubtful cells that keep a notice out, or None when a clear one does."""
    doubts: list[str] = []
    if row.closes is None:
        if options.open_only or options.due_before:
            # An award takes no bids, so its blank deadline is not a gap.
            if row.kind in _NO_BID_LABELS and not options.notice_type:
                return None
            doubts.append("unreadable_deadline" if row.due_day else "no_deadline")
    elif options.open_only and row.closes <= now:
        if not _is_early(row.kind, row.due_day, row.posted):
            return None
        doubts.append("deadline_before_posting")
    elif options.due_before and row.due_day > options.due_before.isoformat():
        return None
    if options.state and row.state != options.state:
        if row.state:
            return None
        if not options.include_no_state:
            doubts.append("no_state_named")
    if options.set_aside:
        codes = _SET_ASIDES.get(options.set_aside)
        if not (row.set_aside in codes if codes else row.set_aside not in ("", "NONE")):
            if row.set_aside:
                return None
            doubts.append("no_set_aside_stated")
    return doubts


@dataclass
class _Match:
    """A notice that no published value rules out."""

    index: int
    doubts: list[str]
    in_title: bool


def _matches(rows: list[_Row], options: NoticeSearch, now: float) -> list[_Match]:
    kinds = _TYPES[options.notice_type] if options.notice_type else None
    naics, psc = options.naics or "", (options.psc or "").upper()
    tests = _word_tests(options.query) if options.query else []
    in_agency = cache(_agency_test(options.agency)) if options.agency else None
    matches: list[_Match] = []
    for index, row in enumerate(rows):
        if kinds and row.kind not in kinds:
            continue
        if not row.naics.startswith(naics) or not row.psc.startswith(psc):
            continue
        doubts = _doubts(row, options, now)
        if doubts is None or (in_agency and not in_agency(row.agency)):
            continue
        matches.append(_Match(index, doubts, _has_words(row.title, tests)))
    return matches


def _scan(archive: _Archive, options: NoticeSearch, since: str, now: float) -> _Found:
    rows = list(takewhile(lambda row: row.posted[:10] >= since, archive.rows))
    matches = _matches(rows, options, now)
    in_description = archive.with_words(
        (
            match.index
            for match in matches
            if not match.in_title and (options.search_descriptions or not match.doubts)
        ),
        _word_tests(options.query or ""),
    )
    found: list[int] = []
    newer: list[int] = []
    left_out: Counter[str] = Counter()
    for match in matches:
        if not match.in_title and match.index not in in_description:
            continue
        in_words = match.in_title or options.search_descriptions
        replaced_by = None if options.include_older_postings else archive.replaced_by(match.index)
        if replaced_by is not None:
            if in_words and not match.doubts:
                newer.append(replaced_by)
        elif not in_words:
            left_out["words_only_in_description"] += 1
        elif match.doubts:
            left_out[match.doubts[0] if len(match.doubts) == 1 else "two_or_more_reasons"] += 1
        else:
            found.append(match.index)
    shown = set(found)
    for index in newer:
        left_out["older_postings" if index in shown else "only_older_posting_matches"] += 1
    found.sort(key=lambda index: rows[index].notice_id)
    found.sort(key=lambda index: rows[index].posted, reverse=True)
    if options.open_only:
        found.sort(key=lambda index: rows[index].closes or 0.0)
    in_agency = cache(_agency_test(options.agency)) if options.agency and not found else None
    known = in_agency is None or any(in_agency(row.agency) for row in rows)
    return _Found(found, left_out, known)


def _contact(record: Record, which: str) -> dict[str, JsonValue] | None:
    """The contact in one set of cells. Text that does not fit its field is kept beside it."""
    cells = {
        key: _line(record[f"{which}Contact{column}"])
        for key, column in (
            ("name", "Fullname"),
            ("title", "Title"),
            ("email", "Email"),
            ("phone", "Phone"),
            ("fax", "Fax"),
        )
    }
    if not any(cells.values()):
        return None
    published, address, phone = (
        # Agencies type this text, and a very long cell would make the patterns slow.
        None if text is None or _PLACEHOLDER.fullmatch(text) else text[:_CONTACT_CHARS]
        for text in (cells["name"], cells["email"], cells["phone"])
    )
    name = published
    if published and (_NOT_A_NAME.search(published) or len(published) > 80):
        name = None
        split = _NAME_THEN_PHONE.fullmatch(published)
        if split and not _PHONE_LABEL.search(split[1]) and not _NOT_A_NAME.search(split[1]):
            name = split[1]
    if phone:
        digits = re.sub(r"\D", "", phone)
        phone = phone if len(digits) >= 7 and len(set(digits)) > 1 else None
    if address:
        address = address.rstrip(".,;")
        address = address if _EMAIL.fullmatch(address) else None
    # DLA and Navy offices type the phone and address into the name cell. Two of either could
    # belong to two people, so only a single one is used.
    if published and not phone and "fax" not in published.lower():
        phones = set(_PHONE.findall(published))
        phone = phones.pop() if len(phones) == 1 else None
    if published and not address:
        addresses = set(_EMAIL.findall(published))
        address = addresses.pop() if len(addresses) == 1 else None
    contact: dict[str, JsonValue] = {
        "role": f"{which.lower()} contact on the notice",
        **cells,
        "name": name,
        "email": address,
        "phone": phone,
    }
    for key, text in cells.items():
        if text and text != contact[key]:
            contact[f"{key}_as_published"] = text
    if address and _FREE_MAIL.search(address):
        contact["email_note"] = "This may be a personal mailbox."
    return contact


def _city(text: str) -> str | None:
    """A city in mixed case. One in capitals can be cut, such as YORK for New York."""
    text = text.replace("N/A", "").strip(" ,.")
    if re.fullmatch(_CITY, text) and not re.search(rf"\s{_STREET_TYPE}", text, re.IGNORECASE):
        return text
    return None


def _name_and_city(text: str) -> tuple[str, str | None, str | None]:
    """Split a name from the street and city after it. Add a note when the split is unsure."""
    number = _HOUSE_NUMBER.search(text)
    endings = [
        found.end()
        for found in _LEGAL_ENDING.finditer(text)
        if not (found["unsure"] and number and number.start() < found.start())
    ]
    if endings:
        street = _HOUSE_NUMBER.search(text, endings[0])
        stop = street.start() if street else len(text)
        name = text[: max(at for at in endings if at <= stop)]
        if not (_STREET.search(name) or _STATE_AND_ZIP.search(name)):
            return name, _city(text[len(name) :]), None
    if number and not number.start():
        return "", None, "The cell starts with an address and gives no clear name."
    if number:
        known = _STREET.search(text, number.start())
        note = None if known else "The cell also holds an address, so this name may be cut short."
        return text[: number.start()], None, note
    if split := _CAPITALS_THEN_CITY.fullmatch(text):
        return split[1], split[2], None
    return (
        text,
        None,
        "The cell runs the name and city together, so this name may end with the city.",
    )


def _agrees(state: str, code: str | None) -> bool:
    """Whether a ZIP code lies in a state. A blank or unlisted code does not contradict it."""
    return code is None or _zip_state(code) in (state, None)


def _street_and_city(text: str, city: str | None) -> tuple[str | None, str | None]:
    """Split the address after a name. Both are None when the end of the street is not clear."""
    text = text.strip(" ,")
    if not _HOUSE_NUMBER.match(f" {text}"):
        return None, None
    if city and text.lower().endswith(f" {city.lower()}"):
        return text[: -len(city)].strip(" ,"), city
    found = _CLEAR_STREET.fullmatch(text)
    if found and not _UNCLEAR_CITY.search(found[2] or ""):
        return found[1], _city(found[2] or "")
    split = _CAPITALS_THEN_CITY.fullmatch(text)
    return (split[1], split[2]) if split else (None, None)


def _winner(cell: str) -> dict[str, JsonValue]:
    """The awardee cell as published, and the name, street, city and state read from it."""
    facts: dict[str, JsonValue] = dict.fromkeys(
        ("awardee", "awardee_note", "awardee_street", "awardee_city", "awardee_state")
    )
    text = _line(cell)
    facts |= {"awardee_text": text, "awardee_address_note": None}
    if text is None or _PLACEHOLDER.fullmatch(text):
        return facts
    end = _ADDRESS_END.search(text)
    if end is None and not re.search(r"\d", text):
        return facts | {"awardee": text}
    head = text[: end.start()] if end else text
    # Some cells hold only a ZIP code.
    if not head:
        return facts
    state, code = (end["state"], end["zip"]) if end else (None, None)
    full = re.search(rf"\b([A-Z]{{2}}) USA ({_ZIP})(.*)$", head)
    if full:
        state, code, head = full[1], full[2], head[: full.start()].strip()
    name, city, note = _name_and_city(head)
    rest = head[len(name) :]
    if full:
        city = _city(full[3])
    street = None
    if name and not note:
        street, street_city = _street_and_city(rest, city)
        city = city or (None if full else street_city)
    if end is None and name == text:
        note = None
    # A company gives an ending such as LLC, or a suite. A person gives neither.
    at_home = street and (
        re.search(r"\bAPT\b", rest, re.IGNORECASE)
        or not (
            _LEGAL_ENDING.search(name)
            or _ORGANIZATION.search(name)
            or re.search(r"\b(?:STE|SUITE)\b", rest, re.IGNORECASE)
        )
    )
    return facts | {
        "awardee": name.strip(" ,") or None,
        "awardee_note": note,
        "awardee_street": street,
        "awardee_city": city,
        "awardee_state": state if state in _PLACE_CODES and _agrees(state, code) else None,
        "awardee_address_note": "This may be a home address." if at_home else None,
    }


_AWARD_COLUMNS = ("AwardNumber", "AwardDate", "Award$", "Awardee")


def _award(record: Record) -> dict[str, JsonValue]:
    amount = record["Award$"].strip()
    number = _AMOUNT.fullmatch(amount)
    value = float(number[1].replace(",", "")) if number else 0.0
    facts: dict[str, JsonValue] = {
        "award_number": _line(record["AwardNumber"]),
        "award_date": _line(_MIDNIGHT.sub("", record["AwardDate"])),
        "award_amount": value if value > 0 else None,
        **_winner(record["Awardee"]),
    }
    if amount and value <= 0:
        facts["award_amount_as_published"] = _line(amount)
    return facts


def _place(record: Record) -> str | None:
    parts = [
        text
        for name in ("PopStreetAddress", "PopCity", "PopState", "PopZip", "PopCountry")
        if (text := _cell(record, name))
    ]
    return ", ".join(parts) or None


def _facts(record: Record) -> dict[str, JsonValue]:
    due = _deadline(record["ResponseDeadLine"])
    published_due = _line(record["ResponseDeadLine"])
    link = record["Link"].strip()
    state, source = _work_state(record)
    facts: dict[str, JsonValue] = {
        "notice_id": record["NoticeId"].lower(),
        "title": _line(record["Title"]),
        "notice_type": _line(record["Type"]),
        "solicitation_number": _line(record["Sol#"]),
        "original_notice_type": _line(record["BaseType"]),
        "department": _line(record["Department/Ind.Agency"]),
        "department_code": _line(record["CGAC"]),
        "agency": _line(record["Sub-Tier"]),
        "agency_code": _line(record["FPDS Code"]),
        "office": _line(record["Office"]),
        "office_code": _line(record["AAC Code"]),
        "office_level": _line(record["OrganizationType"]),
        "office_city": _line(record["City"]),
        "office_state": _line(record["State"]),
        "office_zip": _line(record["ZipCode"]),
        "office_country": _line(record["CountryCode"]),
        "state": state,
        "state_note": f"The state cell is blank. This one comes from the {source}."
        if source
        else None,
        "posted": record["PostedDate"].replace(" ", "T"),
        "deadline": published_due if due else None,
        "deadline_note": None,
        "set_aside": _line(record["SetASide"]) or _set_aside_code(record["SetASideCode"]) or None,
        "set_aside_code": _line(record["SetASideCode"]),
        "naics": _line(record["NaicsCode"]),
        "psc": _line(record["ClassificationCode"]),
        "place_of_performance": _place(record),
        "place_as_published": {
            "street": _line(record["PopStreetAddress"]),
            "city": _line(record["PopCity"]),
            "state": _line(record["PopState"]),
            "zip": _line(record["PopZip"]),
            "country": _line(record["PopCountry"]),
        },
        "contacts": [
            contact for which in ("Primary", "Secondary") if (contact := _contact(record, which))
        ],
        "active": _line(record["Active"]),
        "archive_date": _line(record["ArchiveDate"]),
        "archive_type": _line(record["ArchiveType"]),
        "additional_info_link": _line(record["AdditionalInfoLink"]),
        "url": link if link.startswith("https://") else None,
    }
    notes = []
    if published_due is None:
        notes.append("The notice gives no deadline.")
    elif due is None:
        notes.append(f"The notice gives an unreadable deadline: {published_due}")
    else:
        if _is_early(record["Type"], due.at.date().isoformat(), record["PostedDate"]):
            notes.append("The deadline is before the posting date and may be a typing error.")
        if not due.has_time:
            notes.append(
                "The notice gives a date but no time of day. It counts as open through that day."
            )
        elif due.at.tzinfo is None:
            notes.append("The notice gives no time zone.")
    facts["deadline_note"] = " ".join(notes) or None
    # A few other notices also have award cells.
    if record["Type"] in _DECIDED or any(record[name].strip() for name in _AWARD_COLUMNS):
        facts.update(_award(record))
    return facts


def _event(facts: dict[str, JsonValue], record: Record, summary: str | None) -> Event:
    title = str(facts["title"] or "Untitled notice")
    posted = datetime.fromisoformat(str(facts["posted"]))
    due = _deadline(record["ResponseDeadLine"])
    names = [str(facts[key]) for key in ("department", "agency", "office") if facts[key]]
    identifiers = {
        key: str(facts[key])
        for key in ("notice_id", "solicitation_number", "award_number")
        if facts.get(key)
    }
    return Event(
        id=f"{SamOpportunities.provider_id}:{facts['notice_id']}",
        provider=SamOpportunities.provider_id,
        title=title[:300],
        name=title[:300],
        summary=summary[:_EXCERPT_CHARS] if summary else None,
        url=str(facts["url"]) if facts["url"] else None,
        identifiers=identifiers,
        published_at=posted,
        start_at=posted,
        end_at=due.ends if due else None,
        location=str(facts["place_of_performance"]) if facts["place_of_performance"] else None,
        organizer=", ".join(dict.fromkeys(names)) or None,
        attributes=facts,
    )


class SamOpportunities(SourceAdapter):
    provider_id = "sam-opportunities"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory(_CHECK_VERSION_SECONDS)
        self._archive: _Archive | None = None
        self._lock = asyncio.Lock()
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"notices.search", "notices.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="SAM.gov Contract Opportunities",
            description=(
                "Find open federal bids, solicitations, set-asides and award notices by industry, "
                "state and agency, with the buyer's contact. No key needed."
            ),
            homepage="https://sam.gov/",
            license="U.S. Government work",
            attribution="SAM.gov (U.S. General Services Administration)",
            capabilities=(
                CapabilityDescriptor(
                    id="notices.search",
                    summary=(
                        "Find open federal government bids, solicitations, RFPs and small-business "
                        "set-asides by keyword, industry, state, agency and deadline, with the "
                        "contracting officer's email and phone."
                    ),
                    input_model=NoticeSearch,
                ),
                CapabilityDescriptor(
                    id="notices.get",
                    summary=(
                        "Read one SAM.gov contract notice in full by its notice ID, with the "
                        "description, buyer contacts, deadline and any award winner and amount."
                    ),
                    input_model=NoticeGet,
                ),
            ),
        )

    async def _version(self) -> str:
        first = await self._http.get(
            FILE_URL,
            allowed_hosts=HOSTS,
            headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"},
        )
        ensure_success(first, provider=self.provider_id)
        # Without a version from the publisher, a new day counts as a new file.
        return first.header("etag") or first.header("last-modified") or _now().date().isoformat()

    async def _read_until(
        self, enough: Callable[[_Archive], bool], likely_last: Callable[[bytes], bool]
    ) -> _Archive:
        """Read on from where the last call stopped until ``enough``, or to the end.

        The next piece downloads while this one is parsed, unless this one is ``likely_last``.
        """
        try:
            version = await self._memory.remember("version", self._version)
            held = self._archive
            if held is not None and held.version == version and (held.complete or enough(held)):
                return held
            async with self._lock:
                archive = self._archive
                if archive is None or archive.version != version:
                    archive = self._archive = _Archive(
                        version,
                        read_pieces(
                            self._http,
                            self._settings,
                            provider=self.provider_id,
                            url=FILE_URL,
                            allowed_hosts=HOSTS,
                            max_bytes=_MAX_FILE_BYTES,
                        ),
                    )
                try:
                    while not (archive.complete or enough(archive)):
                        piece = archive.ahead
                        if piece is None:
                            piece = await anext(archive.pieces)
                        archive.ahead = None
                        parsing = asyncio.to_thread(archive.add, piece)
                        if piece.end >= piece.total or likely_last(piece.content):
                            await parsing
                        else:
                            _, archive.ahead = await asyncio.gather(parsing, anext(archive.pieces))
                except BaseException:
                    # A read that stopped part way cannot continue, so the next call starts over.
                    self._archive = None
                    raise
                return archive
        except UpstreamError:
            self._memory = Memory(_CHECK_VERSION_SECONDS)
            raise

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "notices.search" and isinstance(options, NoticeSearch):
            return await self._search(options)
        if capability_id == "notices.get" and isinstance(options, NoticeGet):
            return await self._get(options.notice_id.lower())
        raise InvalidOptions("Expected notices.search or notices.get")

    async def _search(self, options: NoticeSearch) -> AdapterResult:
        skip, now = _parse_cursor(options.cursor) if options.cursor else (0, _now())
        since = options.posted_from or (now - timedelta(days=_DEFAULT_DAYS)).date()
        day = since.isoformat()
        archive = await self._read_until(
            lambda held: held.covers(day), lambda content: _last_day(content) < day
        )
        found = await asyncio.to_thread(_scan, archive, options, day, now.timestamp())
        total = len(found.indexes)
        notices: list[JsonValue] = []
        items: list[Primitive] = []
        page = found.indexes[skip : skip + options.limit]
        for record in await asyncio.to_thread(lambda: [archive.record(index) for index in page]):
            facts = _facts(record)
            text = _line(record["Description"])
            facts["description_excerpt"] = text[:_EXCERPT_CHARS] if text else None
            facts["description_cut"] = text is not None and len(text) > _EXCERPT_CHARS
            notices.append(facts)
            items.append(_event(facts, record, text))
        end = skip + len(notices)
        whole = archive.complete and archive.oldest_day >= day
        data: dict[str, JsonValue] = {
            "notices": notices,
            "count": len(notices),
            "total": total,
            "posted_from": archive.oldest_day if whole else day,
            "whole_file_searched": whole,
            "left_out": {why: count for why in _LEFT_OUT if (count := found.left_out[why])},
            **self._dates(archive),
            "note": self._note(options, archive, day, whole, found, now),
        }
        return AdapterResult(
            data=data,
            primitives=items,
            source_urls=[archive.source_url],
            page=Page(
                total=total,
                # Later pages keep the time of the first one. A deadline that passes in between
                # would otherwise shift the list.
                next_cursor=f"{end}@{now:%Y-%m-%dT%H:%M:%S}Z" if notices and end < total else None,
            ),
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    async def _get(self, notice_id: str) -> AdapterResult:
        def enough(held: _Archive) -> bool:
            # Read to the end of that day, where a newer posting could still appear.
            index = held.ids.get(notice_id)
            return index is not None and held.covers(held.rows[index].posted[:10])

        archive = await self._read_until(enough, lambda content: notice_id.encode() in content)
        index = archive.ids.get(notice_id)
        if index is None:
            raise ResourceNotFound(
                f"SAM.gov's file of active notices has no notice {notice_id}. It may be closed, "
                "archived or newer than the file.",
                details=self._dates(archive),
            )
        record = await asyncio.to_thread(archive.record, index)
        facts = _facts(record)
        text = _tidy(record["Description"])
        facts["description"] = text if text.strip() else None
        facts["description_cut"] = len(record["Description"]) >= _PUBLISHER_DESCRIPTION_CHARS
        facts["newer_posting"] = None
        replaced_by = archive.replaced_by(index)
        if replaced_by is not None:
            newer = _facts(archive.record(replaced_by))
            facts["newer_posting"] = {
                key: newer[key] for key in ("notice_id", "posted", "deadline", "url")
            }
        return AdapterResult(
            data={
                "notices": [facts],
                "count": 1,
                "total": 1,
                **self._dates(archive),
                "note": self._source_note(archive)
                + (
                    " A newer posting replaced this one. See newer_posting."
                    if facts["newer_posting"]
                    else ""
                )
                + (
                    " GSA's file cuts this description at 32,000 characters. Open url for the rest."
                    if facts["description_cut"]
                    else ""
                ),
            },
            primitives=[_event(facts, record, _line(record["Description"]))],
            source_urls=[archive.source_url],
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    @staticmethod
    def _dates(archive: _Archive) -> dict[str, JsonValue]:
        return {
            "file_date": archive.modified.date().isoformat() if archive.modified else None,
            "newest_posting": archive.rows[0].posted[:10],
        }

    @staticmethod
    def _source_note(archive: _Archive) -> str:
        dated = f" dated {archive.modified.date().isoformat()}" if archive.modified else ""
        return (
            f"From GSA's daily file{dated}. Changes since then are missing, so open the notice "
            "before you act. Contacts are the people named on the notice, usually the buying "
            "office or its broker. A null field was blank or could not be read. Text that could "
            "not be read is in awardee_text or a field that ends in as_published."
        )

    def _note(
        self,
        options: NoticeSearch,
        archive: _Archive,
        day: str,
        whole: bool,
        found: _Found,
        started: datetime,
    ) -> str:
        notes = []
        if options.cursor and archive.modified and archive.modified > started:
            notes.append(
                "The file changed after the first page, so notices may repeat or be missing. "
                "Start again without cursor."
            )
        if not found.indexes:
            notes.append("No notice matched. That does not prove there is none.")
            if not found.agency_known:
                notes.append(
                    "No agency or office in these notices has the words in agency. "
                    "Try its full name or its department."
                )
            used = [
                name
                for name in ("query", "naics", "psc", "state", "agency", "set_aside", "notice_type")
                if getattr(options, name)
            ]
            earlier = "" if whole else " or an earlier posted_from"
            notes.append(f"Try a wider search on {', '.join(used)}{earlier}.")
        if whole:
            notes.append(f"Covers the whole file, back to {archive.oldest_day}.")
        else:
            notes.append(f"Covers notices posted since {day}.")
            if options.open_only:
                notes.append("Older ones can still be open. Set posted_from earlier to add them.")
        left_out = [
            text.format(count) for why, text in _LEFT_OUT.items() if (count := found.left_out[why])
        ]
        if left_out:
            notes.append(f"Matches left out: {', '.join(left_out)}.")
        if options.notice_type in ("award", "justification"):
            notes.append(
                "Award amounts are typed by the agency and can be a ceiling for many winners."
            )
        if found.indexes:
            notes.append(
                f"An excerpt stops at {_EXCERPT_CHARS} characters. When description_cut is true, "
                "notices.get has the rest."
            )
        return " ".join([*notes, self._source_note(archive)])


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [SamOpportunities(settings, http)]
