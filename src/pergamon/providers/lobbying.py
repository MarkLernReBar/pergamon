"""Who pays for lobbying in Washington, from the Senate and House disclosure register on lda.gov.

A lobbying firm reports its income from each client every quarter. A company with its own lobbyists
reports its expenses instead, and those already hold what it paid to outside firms. An amended
report replaces the one before it. So the two kinds of amount are never added together here, and
only the newest version of a report counts.

The API gives 25 reports a page and allows 15 requests a minute without a key. A call reads newest
reports first, stops in time and says what it did not read. Pages are kept, so the same call can
read further a minute later.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
import time
import unicodedata
from collections import Counter, OrderedDict, defaultdict, deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from importlib import resources
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError, UpstreamRateLimited, UpstreamRejected
from pergamon.http import HttpGateway, HttpResult, ensure_success, note_held, note_unread
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter

HOST = "lda.gov"
_API = f"https://{HOST}/api/v1"
_PAGE_ROWS = 25
# The publisher allows 15 requests in a minute. One is left for a retry.
_MINUTE_REQUESTS = 14
_CALL_PAGES = 10
_CALL_SECONDS = 9.0
_LONGEST_WAIT = 4.0
_TIMEOUT_SECONDS = 12.0
_KEPT_PAGES = 80
_KEPT_SECONDS = 3_600
# A long list cannot be sorted by the publisher, so the largest reports are asked for first.
_FLOORS = (1_000_000, 200_000)
_FIRST_YEAR = 2008
_PLACES = US_STATES | {
    "washington dc": "DC",
    "puerto rico": "PR",
    "guam": "GU",
    "us virgin islands": "VI",
    "virgin islands": "VI",
    "american samoa": "AS",
    "northern mariana islands": "MP",
}
_QUARTERS = ("first_quarter", "second_quarter", "third_quarter", "fourth_quarter")

_LEGAL = frozenset(
    "INC INCORPORATED LLC CORP CORPORATION CO COS COMPANY COMPANIE LTD LIMITED LP LLP PLLC PC PLC "
    "PBC SUBSIDIARY SUBSIDIARIE AFFILIATE AFFILIATED VARIOU ITS ALL OTHER".split()
)
# Amazon.com Services and Meta Platforms are what people call Amazon and Meta. These lists hold no
# plural s, as _core drops it.
_TAILS = _LEGAL | frozenset("CLIENT COM CORPORATE HOLDING NA SERVICE US USA".split())
_GENERIC = _TAILS | frozenset(
    "GLOBAL GROUP INTERNATIONAL MANAGEMENT OPCO OPERATION PLATFORM TECHNOLOGY TECHNOLOGIE "
    "WORLDWIDE".split()
)
_USA = frozenset({"US", "USA"})
_JOINERS = frozenset({"AND", "THE", "OF", "FOR"})
# The publisher finds a word only by its first letters, so these need another search.
_SPELLINGS = {"ATT": "AT T", "TMOBILE": "T MOBILE", "WALMART": "WALMART"}
_SPELLINGS |= dict.fromkeys(("JPMORGAN", "JPMORGANCHASE"), "JP")
# Clients are listed under the full name, never under these.
_SHORT_NAMES = {
    "P&G": "Procter and Gamble",
    "J&J": "Johnson and Johnson",
    "GM": "General Motors",
    "BMS": "Bristol Myers Squibb",
    "ALPHABET": "Google",
}
# Outside firms write SpaceX and the company itself files under its legal name.
_LEGAL_NAMES = {"SPACEX": "Space Exploration Technologies"}
_ON_BEHALF = re.compile(r"[(*]?\bO[./ ]?B[./ ]?O\b[./]*|[(*]?\bON BEHALF OF\b")
_OTHER_NAME = re.compile(
    r"[()\[\]]|\b[FAD]/?[KB]/?A\b[:.]?|\b(?:NOW )?FORMERLY\b(?: (?:KNOWN|REPORTED|FILED) AS)?"
    r"|\bDOING BUSINESS AS\b"
)
_BILL = re.compile(r"(?<![\w.])(?:(H)\.? ?R|S)\.? ?(\d{1,5})\b", re.IGNORECASE)
_COMPOUNDS = (("health", "care"), ("cyber", "security"), ("child", "care"))
# Common names that the register's own list of agencies does not hold.
_AGENCY_NAMES = {
    "CONGRESS": ("SENATE", "HOUSE OF REPRESENTATIVES"),
    "HOUSE": ("HOUSE OF REPRESENTATIVES",),
    "PENTAGON": ("Defense, Dept of (DOD)",),
    "WAR": ("Defense, Dept of (DOD)",),
    "DOE": ("Energy, Dept of",),
    "USPTO": ("Patent & Trademark Office (PTO)",),
    "CBP": ("U.S. Customs & Border Protection",),
    "ATF": ("Bureau of Alcohol Tobacco Firearms & Explosives",),
    "FHWA": ("Federal Highway Administration (FHA)",),
}
_LICENSE = (
    "Public record. The LDA.gov API terms set no controls over end use. They ask users to give the "
    "date the data was retrieved and to state clearly that the \u201cSenate Office of Public "
    "Records cannot vouch for the data or analyses derived from these data after the data have "
    "been retrieved from LDA.gov.\u201d The content may not be modified and still be cited as "
    "LDA.gov, and the Senate seal may not be used. The API allows 15 requests a minute without a "
    "key. https://lda.gov/api/tos/"
)
_DISCLAIMER = (
    "Senate Office of Public Records cannot vouch for the data or analyses derived from these data "
    "after the data have been retrieved from LDA.gov."
)
_PERSONAL = (
    "contact, signed_by and the lists of lobbyists name real people, and a small firm's "
    "address and phone may be a home. This is personal."
)
_AMOUNT_NOTE = (
    "A lobbying firm reports what the client paid it. A company with its own lobbyists reports all "
    "its lobbying costs, which already include outside firms. The two are not added together. The "
    "totals are worked out here from the newest version of each report. Amounts are the filers' "
    "own estimates, mostly rounded to $10,000, and nobody checks them. A report without an amount "
    "means less than $5,000."
)
_ISSUE_NOTE = (
    "An amount covers all lobbying on that report. Reports do not split it by issue or bill."
)
_MATCH_NOTE = (
    "Each amount adds only the reports that fit this search. clients.get gives the full spending "
    "of a company."
)
_SCOPE_NOTE = "This covers lobbying of the federal government only, not states or cities."

Report = dict[str, Any]


class _Period(BaseModel, extra="forbid", str_strip_whitespace=True):
    year: int | None = Field(
        default=None,
        ge=_FIRST_YEAR,
        le=2100,
        description="Calendar year, from 2008. Quarterly reports start then.",
    )
    quarter: int | None = Field(default=None, ge=1, le=4, description="Quarter of the year.")


_LIMIT = Field(default=10, ge=1, le=100, description="How many rows to return.")
_OFFSET = Field(default=0, ge=0, le=5_000, description="How many rows to skip.")


class ClientSearch(_Period):
    issue: str | None = Field(
        default=None,
        min_length=2,
        max_length=200,
        description=(
            "Words in the lobbying issues, such as cybersecurity, drug pricing or a bill number. "
            "Put OR between phrases to take any of them, such as data center OR power grid."
        ),
    )
    issue_area: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "One of the 79 official issue areas, by code or name, such as PHA, Pharmacy or "
            "Banking. The register cannot search by area, so add an issue, state or firm. The "
            "answer lists the areas that were used."
        ),
    )
    company: str | None = Field(
        default=None, min_length=2, max_length=150, description="Name of the client company."
    )
    firm: str | None = Field(
        default=None, min_length=2, max_length=150, description="Name of the lobbying firm."
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=30,
        description=(
            "US state of the client's address, such as Texas or TX. Many large companies give "
            "their Washington office, so they are listed under DC."
        ),
    )
    country: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z]{2}$",
        description="Country of the client's address as a two-letter code, such as JP or GB.",
    )
    agency: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description=(
            "Agency that was lobbied, such as FDA, Department of the Treasury or Congress. The "
            "register cannot search by agency, so add an issue, state or firm. The answer lists "
            "the agencies that were used."
        ),
    )
    former_post: str | None = Field(
        default=None,
        min_length=3,
        max_length=100,
        description=(
            "Former government job of a lobbyist, such as Senate Finance Committee. Do not put a "
            "person's name here."
        ),
    )
    new_clients: bool = Field(
        default=False,
        description=(
            "true for new registrations only, which means a company just hired a lobbying firm or "
            "started its own lobbying. Without a year this covers the last 90 days."
        ),
    )
    posted_from: date | None = Field(
        default=None, description="Only reports posted on or after this date, such as 2026-12-01."
    )
    min_amount: int | None = Field(
        default=None,
        ge=1,
        le=100_000_000,
        description="Smallest amount on one report in dollars. Not for new_clients.",
    )
    sort: Literal["largest", "newest"] | None = Field(
        default=None,
        description=(
            "largest puts the biggest amounts first and is the default. newest puts the latest "
            "reports first and is quicker."
        ),
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    @field_validator("state")
    @classmethod
    def _known_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        name = " ".join(re.findall(r"[a-z]+", value.casefold().replace(".", "")))
        code = _PLACES.get(name, name.upper())
        if code not in _PLACES.values():
            raise ValueError("Use a US state such as Texas or TX. Use country elsewhere")
        return code

    @field_validator("country")
    @classmethod
    def _listed_country(cls, value: str | None) -> str | None:
        code = value.upper() if value else None
        return "GB" if code == "UK" else code

    @field_validator("issue", "former_post")
    @classmethod
    def _has_words(cls, value: str | None) -> str | None:
        if value is not None and not _phrases(value):
            raise ValueError("Use at least one word")
        return value

    @model_validator(mode="after")
    def _amount_exists(self) -> ClientSearch:
        if self.new_clients and self.min_amount:
            raise ValueError("A new registration has no amount yet. Leave out min_amount")
        return self


class ClientGet(_Period):
    company: str = Field(
        min_length=2,
        max_length=150,
        description=(
            "Company or other organization, in any spelling, such as Pfizer or Johnson and "
            "Johnson. The full name is quicker for a short name such as Meta."
        ),
    )
    limit: int = Field(
        default=10, ge=1, le=100, description="How many lobbying firms to return in detail."
    )
    offset: int = Field(default=0, ge=0, le=5_000, description="How many firms to skip.")


class FirmClients(_Period):
    firm: str = Field(
        min_length=2,
        max_length=150,
        description="Lobbying firm in any spelling, such as Akin Gump or BGR.",
    )
    sort: Literal["largest", "newest"] = Field(
        default="largest", description="Biggest amounts first or newest clients first."
    )
    limit: int = _LIMIT
    offset: int = _OFFSET


@dataclass(slots=True)
class _Read:
    """What one search gave. ``stopped`` says why pages were left unread."""

    reports: list[Report] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    rows_read: int = 0
    rows: int = 0
    stopped: str = ""
    # Everything posted after this day was read. None means that nothing is left.
    unread_before: date | None = None
    spellings_unread: bool = False

    @property
    def complete(self) -> bool:
        return not self.stopped

    def stop(self, why: str) -> _Read:
        self.stopped = why
        self.unread_before = min((_posted(r).date() for r in self.reports), default=date.max)
        return self

    def new_in(self, other: _Read) -> list[Report]:
        held = {report["filing_uuid"] for report in self.reports}
        return [report for report in other.reports if report["filing_uuid"] not in held]

    def add(self, other: _Read) -> None:
        """Take in another search. What that one left unread is then unread here too."""
        self.reports += self.new_in(other)
        self.urls += other.urls
        self.rows += other.rows
        self.rows_read += other.rows_read
        self.stopped = self.stopped or other.stopped
        days = [day for day in (self.unread_before, other.unread_before) if day]
        self.unread_before = max(days, default=None)
        self.spellings_unread = self.spellings_unread or other.spellings_unread


@dataclass(slots=True)
class _Budget:
    ends: float
    pages: int = _CALL_PAGES

    @property
    def spent(self) -> bool:
        return time.monotonic() > self.ends or self.pages <= 0


def _why(error: UpstreamError) -> str:
    return "limit" if isinstance(error, UpstreamRateLimited) else "error"


def _words(name: str) -> list[str]:
    """Letters and digits of a name in capitals. S.C. becomes SC and United States US."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().upper()
    plain = re.sub(r"\b([A-Z])\.(?=[A-Z]\b)", r"\1", plain.replace("'", "").replace("`", ""))
    plain = re.sub(r"\bUNITED STATES(?: OF AMERICA)?\b", "US", plain)
    return re.findall(r"[A-Z0-9]+", plain)


def _full_name(name: str) -> str:
    short = re.sub(r",? INC\.?$", "", name.upper()).replace(" AND ", "&")
    return _SHORT_NAMES.get(re.sub(r"[\s.]+", "", short), name)


def _us_first(name: str) -> str:
    """CHAMBER OF COMMERCE OF THE U.S.A. is what people call the US Chamber of Commerce."""
    return re.sub(r"^(.+) OF (?:THE )?USA?(?: INC)?$", r"US \1", " ".join(_words(name)))


def _plain(value: Any) -> Any:
    """Text without the HTML codes and the broken invisible space that some filers send."""
    if isinstance(value, str):
        return html.unescape(value).replace("\u00e2\u20ac\u2039", "") if "&" in value else value
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return {k: _plain(v) for k, v in value.items()} if isinstance(value, dict) else value


def _core(name: str, endings: frozenset[str] = _LEGAL) -> tuple[str, ...]:
    """The words that tell a company apart, without a plural s, a legal ending or an and."""
    words = [
        word[:-1] if len(word) > 4 and word.endswith("S") and not word.endswith("SS") else word
        for word in _words(name)
        if word not in _JOINERS
    ]
    end = len(words)
    while end > 1 and words[end - 1] in endings:
        end -= 1
    return tuple(words[:end])


@lru_cache(20_000)
def _names(listed: str) -> tuple[str, tuple[str, ...]]:
    """Read "FIRM OBO ACME (FKA APEX)" as hired through FIRM, with the names ACME and APEX."""
    through, found, rest = listed, None, ""
    found = _ON_BEHALF.search(listed.upper())
    if found:
        through, rest = listed[: found.start()], listed[found.end() :]
    if not _core(rest):
        through, rest = "", listed
    parts = [part.strip(" ,;:*-/") for part in _OTHER_NAME.split(rest.upper())]
    names = tuple(part for part in parts if set(_core(part)) - _LEGAL)
    return through.strip(" ,;:*-/("), names or (listed,)


@lru_cache(2_000)
def _asked(name: str) -> tuple[str, ...]:
    """The words of the name that was typed. T-Mobile USA asks for T-Mobile."""
    return _core(_us_first(name), _LEGAL | _USA)


def _tier(asked: str, listed: str) -> int:
    """0 the same company, 1 the name starts so, 2 it holds every word, 3 something else."""
    best = 3
    core = _asked(asked)
    whole = "".join(core)
    if whole in _LEGAL_NAMES:
        best = _tier(_LEGAL_NAMES[whole], listed)
    for name in _names(listed)[1]:
        for words in {_core(name), _core(_us_first(name))}:
            for end in range(1, len(words) + 1):
                # P&G is not the PG of PG&E.
                joined = end < len(core) and len(whole) < 4
                if "".join(words[:end]) == whole and not joined:
                    best = min(best, 0 if set(words[end:]) <= _GENERIC else 1)
            if set(core) <= set(words):
                best = min(best, 2)
    return best


def _search_words(name: str) -> str:
    """Words for the publisher's search. It wants a word of the name to start with each of them."""
    whole = "".join(_asked(name))
    if whole in _SPELLINGS:
        return _SPELLINGS[whole]
    # McDonald's and McDonalds both start with McDonald.
    stem = re.sub(r"['\u2019`](?:s\b)?", " ", name, flags=re.IGNORECASE)
    core = _asked(stem) or tuple(_words(name))
    if core[0] == "US" and len(core) > 1:
        # U finds US, U.S.A. and United States.
        core = (*core[1:], "U")
    words = " ".join(word for word in core if word != "COM") or "COM"
    # Airlines and Air Lines both start with Air.
    return re.sub(r"\b(AIR|HEALTH) ?(?:LINE|CARE)\b", r"\1", words)


def _other_searches(name: str) -> tuple[list[str], list[str]]:
    """The name with its words split or joined, and shorter words that find more names."""
    core = _asked(name)
    whole = "".join(core)
    split = re.sub(r"(?<=[a-z]{2})(?=[A-Z][a-z]{2})", " ", name)
    same = [_search_words(split)] if split != name else []
    if whole in _LEGAL_NAMES:
        same.append(_search_words(_LEGAL_NAMES[whole]))
    if len(core) == 2 and core[0] != "US":
        same.append(whole)
    words = _search_words(name)
    first = next((word for word in words.split() if len(word) > 2), words)
    # United Health Group is listed as UnitedHealth Group.
    shorter = [" ".join(("".join(core[:2]), *core[2:]))] if len(core) > 2 else []
    shorter += [first] if first != words else []
    return same, shorter + ([whole[:5], whole[:4]] if len(whole) > 5 else [])


def _phrases(text: str) -> list[str]:
    parts = (re.sub(r'["\s]+', " ", part).strip(" -") for part in re.split(r"\s+OR\s+", text))
    return [part for part in parts if re.search(r"[^\W_]", part)]


def _spellings(phrase: str) -> list[str]:
    """HR 1 is also written H.R. 1 and H.R.1, and health care is also healthcare."""
    forms = [phrase]
    bill = _BILL.search(phrase)
    if bill:
        starts = ("H.R. ", "HR ", "H.R.", "HR") if bill[1] else ("S. ", "S ", "S.")
        head, tail = phrase[: bill.start()], phrase[bill.end() :]
        forms += [f"{head}{start}{bill[2]}{tail}" for start in starts]
    for first, second in _COMPOUNDS:
        both = re.compile(rf"\b{first}[ -]?{second}\b", re.IGNORECASE)
        if both.search(phrase):
            forms += [both.sub(f"{first} {second}", phrase), both.sub(first + second, phrase)]
    return forms


def _text_search(text: str) -> tuple[str, re.Pattern[str]]:
    """Whole phrases in each spelling, for the publisher and for the rows here."""
    forms: dict[str, None] = {}
    for phrase in _phrases(text):
        for form in _spellings(phrase):
            forms[form] = None
            if re.search(r"[A-Za-z]{3}$", form) and not form.lower().endswith("ss"):
                forms[form[:-1] if form.lower().endswith("s") else form + "s"] = None
    asked = " OR ".join(f'"{form}"' for form in forms)
    found = "|".join(r"[\W_]+".join(map(re.escape, re.findall(r"[^\W_]+", f))) for f in forms)
    return asked, re.compile(rf"(?<![^\W_])(?:{found})(?![^\W_])", re.IGNORECASE)


@lru_cache(2)
def _listed(kind: str) -> Any:
    """The publisher's own list of issue_areas or agencies."""
    path = resources.files("pergamon.data").joinpath(f"lobbying_{kind}.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _area_codes(asked: str) -> list[str]:
    areas = cast("dict[str, str]", _listed("issue_areas"))
    if asked.upper() in areas:
        return [asked.upper()]
    words = [word for word in _words(asked) if word not in _JOINERS]

    def starts(word: str, name: str) -> bool:
        return any(w.startswith(word) or len(w) > 3 and word.startswith(w) for w in _words(name))

    # Trade is a whole word of one area and only the start of Trademark in another.
    codes = [code for code, name in areas.items() if set(words) <= set(_words(name))]
    if not codes and min(map(len, words), default=0) > 3:
        codes = [code for code, name in areas.items() if all(starts(w, name) for w in words)]
    if not words or not codes:
        names = ", ".join(f"{code} {name}" for code, name in areas.items())
        raise InvalidOptions(f"No issue area is called {asked}. Use issue for free words. {names}")
    return codes


def _agency_words(name: str) -> set[str]:
    short = {"NATIONAL": "NATL", "INTERNATIONAL": "INTL"}
    words = {short.get(word, word) for word in _core(name, frozenset())}
    return words - {"DEPARTMENT", "DEPT", "AGENCY", "US"}


def _agencies_called(asked: str) -> list[str]:
    """Agencies as the register writes them, such as Treasury, Dept of."""
    listed = cast("list[str]", _listed("agencies"))
    words = _agency_words(asked)
    if len(words) == 1 and (known := _AGENCY_NAMES.get(next(iter(words)))):
        return list(known)
    department = {"DEPARTMENT", "DEPT"} & set(_words(asked))
    fits = [name for name in listed if words <= _agency_words(name)]
    found = [name for name in fits if not department or "Dept of" in name]
    if words and found:
        # National Institutes of Health is not the National Institute of Mental Health.
        exact = [name for name in found if _agency_words(re.sub(r"\(.*?\)", "", name)) == words]
        return exact if exact and len(words) > 1 else found
    near = [name for name in listed if words & _agency_words(name)][:8]
    hint = "Close names are " + ", ".join(near) if near else "Use a name such as FDA or Treasury"
    raise InvalidOptions(f"No agency on the register's list is called {asked}. {hint}")


def _today() -> date:
    return datetime.now(UTC).date()


def _latest_due(today: date) -> tuple[int, int]:
    """The newest quarter whose reports were due, 20 days after it ended."""
    day = today - timedelta(days=20)
    quarter = (day.month - 1) // 3
    return (day.year, quarter) if quarter else (day.year - 1, 4)


def _unfinished(params: dict[str, str], today: date) -> str:
    """Why the asked period is not finished. Empty when all its reports were due."""
    if "filing_year" not in params:
        return ""
    year = int(params["filing_year"])
    quarter = params.get("filing_period")
    asked = (year, _QUARTERS.index(quarter) + 1 if quarter else 4)
    latest = _latest_due(today)
    if asked <= latest:
        return ""
    due = _starts((year + asked[1] // 4, asked[1] % 4 + 1)) + timedelta(days=19)
    return (
        f"Reports after {_label(latest)} are not due yet, so {_label(asked) if quarter else year} "
        f"is not finished. Those for {_label(asked)} are due on {due.day} {due:%B %Y}."
    )


def _starts(period: tuple[int, int]) -> date:
    return date(period[0], period[1] * 3 - 2, 1)


def _label(period: tuple[int, int]) -> str:
    return f"{period[0]} Q{period[1]}"


def _period(report: Report) -> tuple[int, int]:
    return int(report["filing_year"]), _QUARTERS.index(report["filing_period"]) + 1


def _number(value: Any) -> int | float | None:
    if value in (None, ""):
        return None
    amount = float(value)
    return int(amount) if amount.is_integer() else amount


def _amount(report: Report) -> int | float | None:
    income = _number(report["income"])
    return _number(report["expenses"]) if income is None else income


def _through(report: Report) -> str:
    """The other firm that hired this one for the client, if the listed name says so."""
    through = _names(report["client"]["name"])[0]
    return "" if _core(through) == _core(report["registrant"]["name"]) else through


def _is_registration(report: Report) -> bool:
    return str(report["filing_type"]) in {"RR", "RA"}


def _own_staff(report: Report) -> bool:
    """True when the company reports its own lobbying. Older reports leave the mark empty."""
    mark = report["client"]["client_self_select"]
    # Some lobbying firms put their income in the box for expenses.
    if mark or (mark is None and _number(report["expenses"]) is not None):
        return True
    names = _names(report["client"]["name"])[1]
    return _core(report["registrant"]["name"]) in {_core(name) for name in names}


def _newest_versions(reports: Iterable[Report]) -> list[Report]:
    """One report for each firm, client and quarter. An amendment replaces what came before."""
    kept: dict[tuple[Any, ...], Report] = {}
    for report in sorted(reports, key=_posted, reverse=True):
        key = (
            report["registrant"]["id"],
            report["client"]["id"],
            _period(report),
            _is_registration(report),
        )
        kept.setdefault(key, report)
    return list(kept.values())


def _posted(report: Report) -> datetime:
    return datetime.fromisoformat(report["dt_posted"])


def _cores(name: str) -> set[tuple[str, ...]]:
    return {_core(part) for part in _names(name)[1]}


def _spend(reports: Sequence[Report]) -> dict[str, Any]:
    """What one company spent in one quarter, from the newest version of its reports."""
    quarterly = [report for report in reports if not _is_registration(report)]
    outsiders = [report for report in quarterly if not _own_staff(report)]
    firms = {core for r in outsiders for core in _cores(r["registrant"]["name"])}
    own: list[int | float | None] = []
    outside: list[int | float | None] = []
    passed_on: list[int | float] = []
    for report in quarterly:
        if _own_staff(report):
            own.append(_amount(report))
        # A firm hired by another firm on this list was paid out of that firm's income.
        elif (through := _through(report)) and _cores(through) & firms:
            passed_on.append(_amount(report) or 0)
        else:
            outside.append(_amount(report))
    from_company = sum(a for a in own if a is not None) if any(a is not None for a in own) else None
    from_firms = sum(a or 0 for a in outside) if any(a is not None for a in outside) else None
    known = [a for a in (from_company, from_firms) if a is not None]
    amount = max(known, default=None)
    source = "company's own report" if amount == from_company else "outside firms"
    return {
        "amount": amount,
        "amount_from": source if amount is not None else None,
        "company_reported": from_company,
        "outside_firms_reported": from_firms,
        **({"paid_by_other_firms_not_added": sum(passed_on)} if passed_on else {}),
        "reports": len(quarterly),
    }


def _by_quarter(reports: Iterable[Report]) -> dict[tuple[int, int], list[Report]]:
    groups: dict[tuple[int, int], list[Report]] = defaultdict(list)
    for report in reports:
        groups[_period(report)].append(report)
    return dict(sorted(groups.items(), reverse=True))


def _total(reports: Iterable[Report]) -> int | float | None:
    amounts = [_spend(group)["amount"] for group in _by_quarter(reports).values()]
    known = [amount for amount in amounts if amount is not None]
    return sum(known) if known else None


def _filled(facts: dict[str, Any]) -> dict[str, JsonValue]:
    return {key: value for key, value in facts.items() if value not in (None, "", [], {})}


def _place(row: dict[str, Any], prefix: str = "") -> str | None:
    """The main office, given only when it differs from the address."""
    if (row.get("ppb_state"), row["ppb_country"]) == (row.get("state"), row["country"]):
        return None
    parts = (row.get("ppb_city"), row.get("ppb_state_display"), row.get("ppb_country_display"))
    if not row["ppb_country"] or (not row.get("ppb_state") and row["ppb_country"] == "US"):
        return None
    return ", ".join(str(part) for part in parts if part) or None


def _firm_facts(report: Report) -> dict[str, JsonValue]:
    firm = report["registrant"]
    street = [firm[f"address_{n}"] for n in range(1, 5)]
    on_report = [
        report["registrant_address_1"],
        report["registrant_address_2"],
        report["registrant_city"],
        report["registrant_state"],
        report["registrant_zip"],
    ]
    same = {firm["address_1"], None, ""} >= {report["registrant_address_1"]}
    return _filled(
        {
            "firm": firm["name"],
            "firm_id": firm["id"],
            "house_id": firm["house_registrant_id"],
            "description": firm["description"],
            "street": ", ".join(part for part in street if part),
            "city": firm["city"],
            "state": firm["state"],
            "zip": firm["zip"],
            "country": firm["country_display"],
            "main_office": _place(firm),
            "address_on_report": None if same else ", ".join(p for p in on_report if p),
            "contact": firm["contact_name"],
            "phone": firm["contact_telephone"],
            "details_updated": str(firm["dt_updated"] or "")[:10],
        }
    )


def _client_facts(report: Report) -> dict[str, JsonValue]:
    client = report["client"]
    return _filled(
        {
            "description": client["general_description"],
            "state": client["state"],
            "country": client["country_display"],
            "main_office": _place(client),
            "is_government_body": client["client_government_entity"],
        }
    )


def _report_facts(report: Report) -> dict[str, JsonValue]:
    amount = _amount(report)
    kind = str(report["filing_type_display"])
    facts = _filled(
        {
            "period": _label(_period(report)),
            "report_type": kind,
            "posted_on": report["dt_posted"][:10],
            "signed_by": report["posted_by_name"],
            "ended_on": report["termination_date"],
            "accounting_method": report["expenses_method"],
            "report_url": report["filing_document_url"],
            "report_id": report["filing_uuid"],
        }
    )
    if _is_registration(report):
        return facts
    small = "No lobbying in this quarter" if "No Activity" in kind else "Less than $5,000"
    return {"amount": amount, **({} if amount is not None else {"amount_note": small}), **facts}


def _short(text: str | None, room: int, wanted: re.Pattern[str] | None = None) -> str | None:
    """The first part of a long text, or the part around the words that were searched."""
    text = " ".join((text or "").split())
    if len(text) <= room:
        return text
    hit = wanted.search(text) if wanted else None
    start = max(0, hit.start() - room // 3) if hit else 0
    start = text.find(" ", start) + 1 if start else 0
    return text[start : start + room].rsplit(" ", 1)[0] + " (shortened)"


def _issues(
    reports: Iterable[Report], room: int, wanted: re.Pattern[str] | None = None
) -> list[JsonValue]:
    """Issue areas with the text of the newest report. ``wanted`` keeps those that hold it."""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    everything = [(r, a) for r in reports for a in r["lobbying_activities"]]
    hits = [(r, a) for r, a in everything if wanted and wanted.search(a["description"] or "")]
    newest: dict[tuple[Any, str], Any] = {}
    for report, activity in hits or everything:
        code = activity["general_issue_code"]
        # An area stands on every quarterly report, so only the newest text of a firm is kept.
        if newest.setdefault((report["registrant"]["id"], code), report) is not report:
            continue
        text = _short(activity["description"], room, wanted)
        issue = found.setdefault(
            (code, text or ""),
            {
                "area": activity["general_issue_code_display"],
                "code": code,
                "details": text,
                "foreign_interest": _short(activity["foreign_entity_issues"], room),
                "agencies": [],
            },
        )
        for agency in activity["government_entities"]:
            if agency["name"] not in issue["agencies"]:
                issue["agencies"].append(agency["name"])
    return [_filled(issue) for issue in found.values()]


def _agencies(reports: Iterable[Report]) -> list[JsonValue]:
    names = Counter(
        name
        for report in reports
        for name in {
            e["name"] for a in report["lobbying_activities"] for e in a["government_entities"]
        }
    )
    return [name for name, _ in sorted(names.items(), key=lambda item: (-item[1], item[0]))]


def _lobbyists(reports: Iterable[Report], post: re.Pattern[str] | None = None) -> list[JsonValue]:
    """Lobbyists with their former government jobs. ``post`` keeps those whose job holds it."""
    people: dict[int, dict[str, Any]] = {}
    for report in reports:
        for activity in report["lobbying_activities"]:
            for entry in activity["lobbyists"]:
                if post and not post.search(entry["covered_position"] or ""):
                    continue
                person = entry["lobbyist"]
                row = people.setdefault(
                    person["id"],
                    {"name": _person(person), "former_government_jobs": None, "new": None},
                )
                row["former_government_jobs"] = (
                    row["former_government_jobs"] or entry["covered_position"]
                )
                row["new"] = row["new"] or entry["new"] or None
        for entry in () if post else report["conviction_disclosures"]:
            person = entry["lobbyist"]
            row = people.setdefault(person["id"], {"name": _person(person)})
            row["disclosed_conviction"] = f"{entry['date']}: {entry['description']}"
    return [_filled(row) for row in people.values()]


def _person(person: dict[str, Any]) -> str:
    nickname = f'"{person["nickname"]}"' if person["nickname"] else None
    parts = (person["first_name"], nickname, person["middle_name"], person["last_name"])
    return " ".join(str(p) for p in (*parts, person["suffix_display"]) if p)


def _related(reports: Iterable[Report]) -> dict[str, JsonValue]:
    """Foreign owners and other organizations that pay for the lobbying."""
    owners: dict[str, JsonValue] = {}
    partners: dict[str, JsonValue] = {}
    for report in reports:
        for row in report["foreign_entities"]:
            owners.setdefault(
                row["name"],
                _filled(
                    {
                        "name": row["name"],
                        "ownership_percent": _number(row["ownership_percentage"]),
                        "contribution": _number(row["contribution"]),
                        "address": row["address"],
                        "city": row["city"],
                        "state": row["state"],
                        "country": row["country_display"],
                        "main_office": _place(row),
                    }
                ),
            )
        for row in report["affiliated_organizations"]:
            street = [row[f"address_{n}"] for n in range(1, 5)]
            partners.setdefault(
                row["name"],
                _filled(
                    {
                        "name": row["name"],
                        "website": row["url"],
                        "street": ", ".join(part for part in street if part),
                        "city": row["city"],
                        "state": row["state"],
                        "zip": row["zip"],
                        "country": row["country_display"],
                        "main_office": _place(row),
                    }
                ),
            )
    return _filled(
        {
            "foreign_owners": list(owners.values()),
            "affiliated_organizations": list(partners.values()),
        }
    )


def _pick(asked: str, reports: list[Report], side: str) -> tuple[list[Report], str, list[Report]]:
    """Reports of the company or firm that was meant, how it matched, and those of other names."""
    tiers: dict[int, list[Report]] = defaultdict(list)
    for report in reports:
        tiers[_tier(asked, report[side]["name"])].append(report)
    others = tiers[0] + tiers[1] + tiers[2]
    if tiers[0]:
        return tiers[0], "name", tiers[1] + tiers[2]
    for tier, matched in ((1, "start_of_name"), (2, "part_of_name")):
        if tiers[tier]:
            groups = Counter(_group(report, side) for report in tiers[tier])
            best = groups.most_common(1)[0][0]
            chosen = [report for report in tiers[tier] if _group(report, side) == best]
            return chosen, matched, [report for report in others if report not in chosen]
    words = set(_asked(asked))
    return [], "", [r for r in reports if words & set(_core(r[side]["name"]))]


def _group(report: Report, side: str = "client") -> str:
    """Delta Air Lines and Delta Airlines are one group."""
    return "".join(_core(_us_first(_names(report[side]["name"])[1][0]), _TAILS))


def _listed_names(reports: Iterable[Report], side: str) -> list[str]:
    return [name for name, _ in Counter(r[side]["name"] for r in reports).most_common()]


def _groups(reports: Iterable[Report], side: str = "client") -> list[list[Report]]:
    groups: dict[str, list[Report]] = defaultdict(list)
    for report in reports:
        groups[_group(report, side)].append(report)
    return list(groups.values())


class LobbyingAdapter(SourceAdapter):
    provider_id = "us-lobbying"

    def __init__(self, http: HttpGateway) -> None:
        super().__init__()
        self._http = http
        self._sent: deque[float] = deque()
        self._pages: OrderedDict[str, tuple[float, datetime, HttpResult]] = OrderedDict()
        self._turn = asyncio.Lock()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="US Lobbying Disclosures",
            description=(
                "Federal lobbying registrations and quarterly reports filed with the Senate and "
                "the House. They name the client, the lobbying firm with address, phone and "
                "contact, the amount per quarter, the issues, the agencies lobbied and the "
                "lobbyists who once served in government."
            ),
            homepage=f"https://{HOST}/",
            license=_LICENSE,
            attribution="U.S. Senate Office of Public Records and Clerk of the House, LDA.gov",
            capabilities=(
                CapabilityDescriptor(
                    id="clients.search",
                    summary=(
                        "Which companies lobby on an issue such as cybersecurity or drug pricing, "
                        "how much do they pay, and which companies just hired a lobbying firm?"
                    ),
                    input_model=ClientSearch,
                ),
                CapabilityDescriptor(
                    id="clients.get",
                    summary=(
                        "How much does this company spend on lobbying each quarter, on which "
                        "issues, through which lobbying firms, and who are its lobbyists?"
                    ),
                    input_model=ClientGet,
                ),
                CapabilityDescriptor(
                    id="firms.clients",
                    summary=(
                        "Which clients does this lobbying firm have, what does each client pay, "
                        "and which clients are new this quarter?"
                    ),
                    input_model=FirmClients,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"clients.search", "clients.get", "firms.clients"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        budget = _Budget(time.monotonic() + _CALL_SECONDS)
        if capability_id == "clients.search":
            return await self._search(cast(ClientSearch, options), budget)
        if capability_id == "clients.get":
            return await self._get(cast(ClientGet, options), budget)
        if capability_id == "firms.clients":
            return await self._firm(cast(FirmClients, options), budget)
        raise KeyError(capability_id)

    async def _page(self, path: str, params: dict[str, str], budget: _Budget) -> HttpResult:
        """One page, from memory or within the 15 requests a minute the publisher allows."""
        key = f"{path}?{sorted(params.items())}"
        async with self._turn:
            kept = self._pages.get(key)
            if kept and kept[0] > time.monotonic():
                note_held(kept[1])
                return kept[2]
            now = time.monotonic()
            while self._sent and self._sent[0] <= now - 60:
                self._sent.popleft()
            wait = self._sent[0] + 60 - now if len(self._sent) >= _MINUTE_REQUESTS else 0.0
            if wait > _LONGEST_WAIT:
                raise UpstreamRateLimited(
                    "LDA.gov allows 15 requests a minute and they are used up. Try again in "
                    f"{int(wait) + 1} seconds",
                    retry_after=int(wait) + 1,
                )
            await asyncio.sleep(wait)
            self._sent.append(time.monotonic())
            budget.pages -= 1
            result = await self._http.request(
                "GET",
                f"{_API}/{path}/",
                allowed_hosts=(HOST,),
                params=params,
                timeout_seconds=_TIMEOUT_SECONDS,
            )
            ensure_success(result, provider="LDA.gov")
            page = result.json()
            if not isinstance(page, dict) or not isinstance(page.get("results"), list):
                raise UpstreamError("LDA.gov changed the form of its answer")
            self._pages[key] = (time.monotonic() + _KEPT_SECONDS, datetime.now(UTC), result)
            while len(self._pages) > _KEPT_PAGES:
                self._pages.popitem(last=False)
            return result

    async def _read(
        self,
        params: dict[str, str],
        budget: _Budget,
        enough: Callable[[list[Report]], bool] = lambda _: False,
    ) -> _Read:
        """Reports newest first, until the last page, enough rows or the end of the budget."""
        read = _Read()
        seen: set[str] = set()
        number = 1
        while True:
            asked = {**params, "ordering": "-dt_posted", "page": str(number)}
            try:
                result = await self._page("filings", asked, budget)
            except UpstreamError as error:
                if number == 1:
                    raise
                return read.stop(_why(error))
            page = cast("dict[str, Any]", _plain(result.json()))
            read.urls.append(result.source_url())
            try:
                read.rows = int(page["count"])
                rows, more = page["results"], page["next"]
                for row in rows:
                    # A search for words lists a report once for each issue that has them.
                    if row["filing_uuid"] not in seen and row["filing_period"] in _QUARTERS:
                        seen.add(row["filing_uuid"])
                        read.reports.append(row)
            except (KeyError, TypeError, ValueError) as error:
                changed = UpstreamError("LDA.gov changed the form of its answer")
                if number == 1:
                    raise changed from error
                return read.stop(_why(changed))
            read.rows_read += len(rows)
            if not more:
                return read
            if enough(read.reports):
                return read.stop("enough")
            if budget.spent:
                return read.stop("time")
            number += 1

    async def _read_on(self, params: dict[str, str], budget: _Budget) -> _Read:
        """A further search. When it cannot run, the answer so far is kept and marked partial."""
        if budget.spent:
            return _Read().stop("time")
        try:
            return await self._read(params, budget)
        except UpstreamError as error:
            return _Read().stop(_why(error))

    async def _read_name(
        self, option: str, name: str, params: dict[str, str], budget: _Budget
    ) -> _Read:
        read = await self._read({**params, option: _search_words(name)}, budget)
        await self._read_spellings(read, option, name, params, budget)
        return read

    async def _read_spellings(
        self, read: _Read, option: str, name: str, params: dict[str, str], budget: _Budget
    ) -> None:
        """Search other spellings, as Exxon Mobil also files as ExxonMobil.

        A company often has outside firms under one spelling and its own report under another. So a
        client without its own report is searched by a shorter word as well.
        """
        side = "client" if option == "client_name" else "registrant"
        core = _asked(name)
        same, shorter = _other_searches(name)
        # Pfizer is searched by PFIZE and United Health Group as UnitedHealth Group.
        wider = core[0][:5] if len(core) == 1 else shorter[0] if len(core) > 2 else ""
        done = {_search_words(name)}
        for words in (*same, *shorter):
            near = [r for r in read.reports if _tier(name, r[side]["name"]) < 2]
            hit = bool(_pick(name, read.reports, side)[0])
            alone = words == wider and not any(map(_own_staff, near))
            useful = not hit or (side == "client" and (words in same or alone))
            if words in done or not read.complete or not useful:
                continue
            done.add(words)
            more = await self._read_on({**params, option: words}, budget)
            new = any(_tier(name, r[side]["name"]) < 2 for r in read.new_in(more))
            if more.stopped and hit and not new:
                # The name itself was read in full, so its amounts still stand.
                more.stopped, more.unread_before, more.spellings_unread = "", None, True
            read.add(more)

    async def _search(self, options: ClientSearch, budget: _Budget) -> AdapterResult:
        today = _today()
        params: dict[str, str] = {}
        period: str | None = None
        posted_from = options.posted_from
        if options.new_clients:
            params["filing_type"] = "RR"
            if not (options.year or options.quarter or posted_from):
                posted_from = today - timedelta(days=90)
        if options.year or options.quarter or not posted_from:
            period = self._set_period(params, options.year, options.quarter, today)
        if posted_from:
            params["filing_dt_posted_after"] = posted_from.isoformat()
        wanted: re.Pattern[str] | None = None
        if options.issue:
            params["filing_specific_lobbying_issues"], wanted = _text_search(options.issue)
        if options.former_post:
            params["lobbyist_covered_position"] = _text_search(options.former_post)[0]
        if options.state:
            params["client_state"] = options.state
        if options.country:
            params["client_country"] = options.country
        if options.min_amount:
            params["filing_amount_reported_min"] = str(options.min_amount)
        company = _full_name(options.company) if options.company else ""
        for name, option in ((company, "client_name"), (options.firm, "registrant_name")):
            if name:
                params[option] = _search_words(name)
        areas = _area_codes(options.issue_area) if options.issue_area else []
        agencies = _agencies_called(options.agency) if options.agency else []
        post = _text_search(options.former_post)[1] if options.former_post else None

        def fits(report: Report) -> bool:
            activities = report["lobbying_activities"]
            return (
                (not company or _tier(company, report["client"]["name"]) < 3)
                and (not options.firm or _tier(options.firm, report["registrant"]["name"]) < 3)
                and (not areas or any(a["general_issue_code"] in areas for a in activities))
                and (
                    not agencies
                    or any(
                        e["name"] in agencies for a in activities for e in a["government_entities"]
                    )
                )
            )

        def rows_of(reports: list[Report]) -> list[list[Report]]:
            return _groups(_newest_versions(filter(fits, reports)))

        needed = options.offset + options.limit

        def enough(reports: list[Report]) -> bool:
            return len(rows_of(reports)) > needed

        # A registration has no amount, so its list is by date.
        newest = options.sort == "newest" or (options.new_clients and options.sort is None)
        try:
            read = await self._read(params, budget, enough if newest else lambda _: True)
        except UpstreamRejected as error:
            if not options.country or error.upstream_status != 400:
                raise
            raise InvalidOptions(
                f"country {options.country} is not a code that LDA.gov knows. Use a two-letter "
                "code such as GB or JP"
            ) from error
        # Every report of ``floor`` and more was read. ``lowest`` is what was searched last.
        floor = lowest = 0
        if not newest and not read.complete:
            floors = [f for f in _FLOORS if f > (options.min_amount or 0)]
            if read.rows <= 4 * _PAGE_ROWS or options.new_clients:
                floors = []
            # The first page holds the newest reports of any size, so it only counts if no other
            # page can be read.
            first, read.reports = read.reports, []
            for lowest in (*floors, 0):
                asked = {**params, "filing_amount_reported_min": str(lowest)} if lowest else params
                before, read = read, await self._read_on(asked, budget)
                # The larger reports stay, as this pass may stop before it reaches them again.
                read.reports += read.new_in(before)
                read.urls = list(dict.fromkeys(before.urls + read.urls))
                if read.complete:
                    floor = lowest
                if len(rows_of(read.reports)) >= needed or not read.complete:
                    break
            read.reports = read.reports or first
        named = [(company, "client_name"), (options.firm, "registrant_name")]
        for name, option in named:
            if name and read.complete and not floor:
                await self._read_spellings(read, option, name, params, budget)
                break
        groups = rows_of(read.reports)
        # They come newest first.
        if not newest:
            groups.sort(key=lambda group: (-(_total(group) or 0), str(group[0]["client"]["name"])))
        shown = groups[options.offset : needed]
        late = _unfinished(params, today)
        notes = [late] if late else []
        if company and company != options.company:
            notes.append(f"{options.company} was read as {company}.")
        if not groups:
            notes.append(self._nothing(options, read))
        elif not shown:
            notes.append(f"offset is past the last of {len(groups)} companies.")
        if floor and read.complete:
            notes.append(
                f"Many reports match, so only those of ${floor:,} and more were read. Set "
                "min_amount or sort newest to see smaller ones."
            )
        elif floor:
            notes.append(
                f"Every report of ${floor:,} and more was read. Smaller ones were read only in "
                "part, so companies that spend less can be missing and amounts can be low."
            )
        elif lowest:
            notes.append(f"Many reports match. Those of ${lowest:,} and more were not all read.")
        notes += self._unread(read)
        if groups and not options.new_clients:
            notes.append(_MATCH_NOTE)
        if options.issue:
            notes.append(_ISSUE_NOTE)
        rows = [self._client_row(group, wanted, post) for group in shown]
        end = options.offset + len(shown)
        unread = read.stopped == "enough" or floor > 0
        more = end < len(groups) or (bool(shown) and unread)
        return self._result(
            {
                "clients": cast(JsonValue, rows),
                "count": len(rows),
                "clients_found": len(groups),
                "period": period,
                "period_finished": not late if period else None,
                "posted_from": posted_from.isoformat() if posted_from else None,
                "min_amount_read": floor or options.min_amount,
                **_filled(
                    {
                        "issue_areas_used": [_listed("issue_areas")[code] for code in areas],
                        "agencies_used": agencies,
                    }
                ),
            },
            read,
            notes,
            [
                self._organization(row, "client", group)
                for row, group in zip(rows, shown, strict=True)
            ],
            Page(
                total=len(groups) if read.complete and not floor else None,
                next_cursor=str(end) if more else None,
            ),
            whole=not floor,
        )

    @staticmethod
    def _nothing(options: ClientSearch, read: _Read) -> str:
        if read.reports and (options.issue_area or options.agency):
            return (
                f"None of the {len(read.reports)} reports that were read fits every filter. The "
                "register cannot search by issue area or agency, so they are checked after reading."
            )
        if not read.complete:
            return "No report fits in the part that was read."
        if read.reports:
            return "The register has reports with a similar name, but none holds the whole words."
        if options.issue and re.search(r"\sor\s", options.issue):
            return (
                "No report holds the whole phrase. Write OR in capitals to take any of its parts."
            )
        return (
            "No report fits. Try other words for the issue, a shorter name or another year. A "
            "company that spends little or lobbies only through a trade group is not listed."
        )

    @staticmethod
    def _set_period(
        params: dict[str, str], year: int | None, quarter: int | None, today: date
    ) -> str:
        """Set the asked period, or the newest quarter whose reports were due."""
        latest = _latest_due(today)
        if quarter or not year:
            year, quarter = year or latest[0], quarter or latest[1]
            if _starts((year, quarter)) > today:
                raise InvalidOptions(f"{year} Q{quarter} has not started")
            params["filing_period"] = _QUARTERS[quarter - 1]
        elif year > today.year:
            raise InvalidOptions(f"{year} has not started")
        params["filing_year"] = str(year)
        return _label((year, quarter)) if quarter else str(year)

    @staticmethod
    def _unread(read: _Read) -> list[str]:
        if read.spellings_unread and read.complete:
            return [
                "Other spellings of the name were not all read. A firm or the company's own report "
                "can be missing, and the amounts can be low. Run the same call again in a minute."
            ]
        if read.complete:
            return []
        if read.stopped == "enough":
            return ["Reading stopped at enough rows. Use a higher offset for more."]
        why = {
            "limit": "because LDA.gov allows 15 requests a minute",
            "error": "because LDA.gov failed on a later page",
        }.get(read.stopped, "to answer in time")
        part = f"{read.rows_read} of {read.rows} listed rows were read, newest first,"
        return [
            f"This answer is partial. {part if read.rows else 'Reading stopped'} {why}. Run the "
            "same call again in a minute to read further, or narrow it."
        ]

    def _client_row(
        self,
        group: list[Report],
        wanted: re.Pattern[str] | None,
        post: re.Pattern[str] | None,
    ) -> dict[str, JsonValue]:
        first, names = group[0], _listed_names(group, "client")
        quarters = [_spend(reports) for reports in _by_quarter(group).values()]
        sources = {q["amount_from"] for q in quarters if q["amount_from"]}
        firms: list[JsonValue] = []
        for report in group[:20]:
            firm = _firm_facts(report)
            firms.append(
                {
                    **{k: firm[k] for k in ("firm", "firm_id", "phone", "contact") if k in firm},
                    "relation": "own staff" if _own_staff(report) else "outside firm",
                    **_filled({"hired_through": _through(report)}),
                    "client_since": report["client"]["effective_date"],
                    **_report_facts(report),
                }
            )
        return {
            "client": names[0],
            **_filled({"also_listed_as": names[1:]}),
            **_client_facts(first),
            "amount": _total(group),
            "amount_from": " and ".join(sorted(sources)) or None,
            "quarters_counted": [_label(quarter) for quarter in _by_quarter(group)],
            "lobbying_firms": firms,
            "issues": _issues(group, 400, wanted),
            "agencies": _agencies(group),
            "lobbyist_count": len(_lobbyists(group)),
            **_filled({"lobbyists_with_that_post": _lobbyists(group, post) if post else None}),
            **_related(group),
        }

    async def _get(self, options: ClientGet, budget: _Budget) -> AdapterResult:
        today = _today()
        params: dict[str, str] = {}
        year = options.year or _latest_due(today)[0]
        period = self._set_period(params, year, options.quarter, today)
        company = _full_name(options.company)
        read = await self._read_name("client_name", company, params, budget)
        found, matched, others = _pick(company, read.reports, "client")
        late = _unfinished(params, today)
        notes: list[str] = [late] if late else []
        if company != options.company:
            notes.append(f"{options.company} was read as {company}.")
        own = any(map(_own_staff, found))
        if matched == "name" and not own and (longer := self._longer_name(company, others)):
            # Outside firms write MasterCard and the company itself files under its legal name.
            found, matched, own = found + longer, "name_and_start_of_name", True
            others = [r for r in others if r not in longer]
            notes.append(
                f"{longer[0]['client']['name']} reports its own lobbying and was counted as the "
                f"same company. Check names_counted if you meant another {company}."
            )
        # PhRMA is also listed under its long name, and old Facebook reports under Meta Platforms.
        names = [_names(name)[1][0] for name in _listed_names(found, "client")]
        renamed = [name for name in names if _tier(company, name) == 3]
        if matched == "name" and renamed and not own:
            second = await self._read_on(
                {**params, "client_name": _search_words(renamed[0])}, budget
            )
            read.add(second)
            more = [r for r in second.reports if r not in found]
            found += [r for r in more if _tier(renamed[0], r["client"]["name"]) == 0]
            others = [r for r in others if r not in found]
            notes.append(f"It is also listed as {renamed[0]}, which was added.")
        current = _newest_versions(found)
        unread = read.unread_before
        other_names = self._other_names(others, "client")
        if not found:
            notes.append(
                await self._ever_listed("clients", company, period, read, other_names, budget)
            )
        elif not matched.startswith("name"):
            notes.append(self._not_exact("client", company, others))
        quarters: list[dict[str, Any]] = []
        for quarter, reports in _by_quarter(current).items():
            # Nobody can report on a quarter before it starts.
            whole = unread is None or unread < _starts(quarter)
            spend = _spend(reports)
            if spend["reports"]:
                quarters.append({"quarter": _label(quarter), **spend, "all_read": whole})
        counted = [q for q in quarters if q["all_read"] and q["amount"] is not None]
        if any(q["amount_from"] == "outside firms" and q["company_reported"] for q in quarters):
            notes.append(
                "In a quarter where outside firms report more than the company did, their sum is "
                "used."
            )
        if any(not q["all_read"] for q in quarters):
            notes.append("Quarters with all_read false are not finished and their amount is low.")
        larger = other_names[0] if other_names else {}
        if (larger.get("amount") or 0) > (_total(current) or 0) and found:
            notes.append(
                f"{larger['name']} has larger reports under a similar name and was not counted."
            )
        firms = sorted(
            _groups(current, "registrant"),
            key=lambda g: (not _own_staff(g[0]), -sum(_amount(r) or 0 for r in g)),
        )
        shown = firms[options.offset : options.offset + options.limit]
        end = options.offset + len(shown)
        rows = [self._firm_row(group) for group in shown]
        facts = next((r for r in current if _own_staff(r)), current[0] if current else None)
        areas = Counter(
            (a["general_issue_code"], a["general_issue_code_display"])
            for r in current
            for a in {a["general_issue_code"]: a for a in r["lobbying_activities"]}.values()
        )
        data: dict[str, JsonValue] = {
            "company": facts["client"]["name"] if facts else None,
            "matched_on": matched or None,
            **(_client_facts(facts) if facts else {}),
            "period": period,
            "period_finished": not late,
            "total_amount": sum(q["amount"] for q in counted) if counted else None,
            "total_covers": [q["quarter"] for q in counted],
            "by_quarter": cast(JsonValue, quarters),
            "firm_count": len(firms),
            "firms": cast(JsonValue, rows),
            "issue_areas": [
                {"code": code, "area": area, "reports": number}
                for (code, area), number in areas.most_common()
            ],
            "agencies": _agencies(current),
            **_related(current),
            "names_counted": cast(JsonValue, _listed_names(found, "client")),
            "other_names": cast(JsonValue, other_names),
        }
        if shown and end < len(firms):
            notes.append(f"{len(firms) - end} more firms follow. Use offset {end}.")
        elif firms and not shown:
            notes.append(f"offset is past the last of {len(firms)} firms.")
        primitives: list[Primitive] = []
        if facts:
            primitives = [
                self._organization(
                    {**_client_facts(facts), "client": data["company"], "amount": None},
                    "client",
                    current,
                )
            ]
        return self._result(
            data,
            read,
            [*notes, *self._unread(read)],
            primitives,
            Page(
                total=len(firms) if read.complete else None,
                next_cursor=str(end) if shown and end < len(firms) else None,
            ),
        )

    @staticmethod
    def _longer_name(company: str, others: list[Report]) -> list[Report]:
        """Reports of the largest client whose name starts so and that has its own lobbyists."""
        starts = [r for r in others if _tier(company, r["client"]["name"]) == 1]
        groups = [group for group in _groups(starts) if any(map(_own_staff, group))]
        return max(groups, key=lambda group: _total(_newest_versions(group)) or 0, default=[])

    @staticmethod
    def _not_exact(kind: str, name: str, others: list[Report]) -> str:
        """Say that another name was taken, so that nobody reads it as the one they typed."""
        more = "This is the only close name. Check that it is the one you meant."
        if others:
            more = "This is the match with the most reports. See other_names."
        return f"No {kind} is listed as just {name}. {more}"

    @staticmethod
    def _other_names(reports: list[Report], side: str) -> list[dict[str, Any]]:
        """Names that hold the asked words and were not counted, largest first."""
        rows: list[tuple[int | float, dict[str, Any]]] = []
        for group in _groups(_newest_versions(reports), side):
            amount = _total(group) if side == "client" else None
            row = _filled(
                {"name": _listed_names(group, side)[0], "reports": len(group), "amount": amount}
            )
            rows.append((amount or 0, row))
        rows.sort(key=lambda item: (-item[0], str(item[1]["name"])))
        return [row for _, row in rows[:15]]

    async def _ever_listed(
        self,
        path: str,
        name: str,
        period: str,
        read: _Read,
        others: list[dict[str, Any]],
        budget: _Budget,
    ) -> str:
        """Say whether a name without a report in this period is in the register at all."""
        kind, option = (
            ("client", "client_name") if path == "clients" else ("firm", "registrant_name")
        )
        if not read.complete:
            return f"No {kind} called {name} was in the part that was read."
        same, shorter = _other_searches(name)
        for words in dict.fromkeys((_search_words(name), *same, *shorter[-2:-1])):
            try:
                result = await self._page(path, {option: words}, budget)
            except UpstreamError:
                note_unread()
                return (
                    f"No {kind} called {name} has a report for {period}. The register of other "
                    "periods could not be read just now."
                )
            rows = cast("dict[str, Any]", _plain(result.json())).get("results", [])
            listed = [row["name"] for row in rows if _tier(name, row["name"]) < 3]
            if listed:
                names = ", ".join(list(dict.fromkeys(listed))[:5])
                return (
                    f"No report for {period}. The register does hold the {kind} {names} from other "
                    "periods. Try another year or quarter."
                )
        near = f"The closest name with a report is {others[0]['name']}. " if others else ""
        return (
            f"No {kind} was found under the spelling {name}. {near}Try a shorter name, the "
            "legal name or the parent company. A company can also lobby only through a trade "
            "group, which this does not show."
        )

    def _firm_row(self, group: list[Report]) -> dict[str, JsonValue]:
        """One lobbying firm or in-house team, with what it did for the company in the period."""
        first = group[0]
        amounts = [_amount(report) for report in group]
        known = [amount for amount in amounts if amount is not None]
        ended = next((r["termination_date"] for r in group if r["termination_date"]), None)
        return {
            **_firm_facts(first),
            "relation": "own staff" if _own_staff(first) else "outside firm",
            **_filled({"hired_through": _through(first), "ended_on": ended}),
            "client_since": min(
                (r["client"]["effective_date"] for r in group if r["client"]["effective_date"]),
                default=None,
            ),
            "amount": sum(known) if known else None,
            "reports": [_report_facts(report) for report in group],
            "issues": _issues(group, 600),
            "lobbyists": _lobbyists(group),
        }

    async def _firm(self, options: FirmClients, budget: _Budget) -> AdapterResult:
        today = _today()
        params: dict[str, str] = {}
        period = self._set_period(params, options.year, options.quarter, today)
        read = await self._read_name("registrant_name", options.firm, params, budget)
        found, matched, others = _pick(options.firm, read.reports, "registrant")
        current = _newest_versions(found)
        other_names = self._other_names(others, "registrant")
        late = _unfinished(params, today)
        notes: list[str] = [late] if late else []
        if not found:
            notes.append(
                await self._ever_listed(
                    "registrants", options.firm, period, read, other_names, budget
                )
            )
        elif matched != "name":
            notes.append(self._not_exact("firm", options.firm, others))
        periods = {_period(report) for report in current}
        clients: list[tuple[list[Report], dict[str, JsonValue]]] = []
        for group in _groups(current):
            first = group[0]
            known = [amount for r in group if (amount := _amount(r)) is not None]
            since = min(str(r["client"]["effective_date"] or "9999") for r in group)
            ended = next((r["termination_date"] for r in group if r["termination_date"]), None)
            clients.append(
                (
                    group,
                    {
                        "client": first["client"]["name"],
                        **_client_facts(first),
                        **_filled({"hired_through": _through(first)}),
                        **({"relation": "own staff"} if _own_staff(first) else {}),
                        "amount": sum(known) if known else None,
                        "client_since": None if since == "9999" else since,
                        "is_new": bool(periods)
                        and since != "9999"
                        and since >= _starts(min(periods)).isoformat(),
                        **_filled({"ended_on": ended}),
                        "reports": [_report_facts(report) for report in group],
                        "issues": _issues(group, 400),
                        "agencies": _agencies(group),
                        "lobbyists": _lobbyists(group),
                        **_related(group),
                    },
                )
            )
        if options.sort == "newest":
            clients.sort(key=lambda item: str(item[1]["client_since"] or ""), reverse=True)
        else:
            clients.sort(
                key=lambda item: (-(cast("float", item[1]["amount"]) or 0), str(item[1]["client"]))
            )
        shown = clients[options.offset : options.offset + options.limit]
        end = options.offset + len(shown)
        if clients and not shown:
            notes.append(f"offset is past the last of {len(clients)} clients.")
        paid: dict[bool, list[float]] = {True: [], False: []}
        for group, row in clients:
            if row["amount"] is not None:
                paid[_own_staff(group[0])].append(cast("float", row["amount"]))
        data: dict[str, JsonValue] = {
            "firm": cast(JsonValue, _firm_facts(current[0])) if current else None,
            "matched_on": matched or None,
            "period": period,
            "period_finished": not late,
            "clients_found": len(clients),
            "new_clients": sum(row["is_new"] is True for _, row in clients),
            "amount_of_all_clients_found": sum(paid[False]) if paid[False] else None,
            **({"own_lobbying_costs": sum(paid[True])} if paid[True] else {}),
            "clients": cast(JsonValue, [row for _, row in shown]),
            "names_counted": cast(JsonValue, _listed_names(found, "registrant")),
            "other_names": cast(JsonValue, other_names),
        }
        return self._result(
            data,
            read,
            [*notes, *self._unread(read)],
            [self._organization(row, "client", group) for group, row in shown],
            Page(
                total=len(clients) if read.complete else None,
                next_cursor=str(end) if shown and end < len(clients) else None,
            ),
        )

    def _organization(
        self, row: dict[str, JsonValue], key: str, reports: Sequence[Report]
    ) -> Primitive:
        newest = max(reports, key=_posted)
        client = newest["client"]
        return Organization(
            id=f"{self.provider_id}:client:{client['id']}",
            provider=self.provider_id,
            title=str(row[key]),
            name=str(row[key]),
            summary=cast("str | None", row.get("description")),
            description=cast("str | None", row.get("description")),
            location=client["state_display"] or client["country_display"],
            url=newest["filing_document_url"],
            identifiers={"lda_client_id": str(client["id"])},
            published_at=_posted(newest),
            attributes=_filled({"amount": row.get("amount"), "state": row.get("state")}),
        )

    @staticmethod
    def _result(
        data: dict[str, JsonValue],
        read: _Read,
        notes: list[str],
        primitives: list[Primitive],
        page: Page,
        whole: bool = True,
    ) -> AdapterResult:
        cut = bool(read.stopped or read.spellings_unread)
        return AdapterResult(
            data={
                **data,
                "complete": read.complete and whole and not read.spellings_unread,
                "reports_read": len(read.reports),
                "retrieved_on": _today().isoformat(),
                "note": " ".join([*notes, _AMOUNT_NOTE, _SCOPE_NOTE, _DISCLAIMER]),
                "personal_data": _PERSONAL,
            },
            source_urls=read.urls,
            primitives=primitives,
            page=page,
            # A repeated call reads further, so a partial answer is not kept.
            cache_ttl_seconds=0 if cut else None,
            partial=cut and read.stopped != "enough",
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [LobbyingAdapter(http)]
