"""Software that a company names in its own open job ads.

The ads come from the job board readers in ``jobs`` and ``jobs_extra``. This module adds a product
list, the sentence that names each product and a reading of how it is named. A list such as
"Splunk, Sentinel or similar" does not show which one is in use, so it is marked as an option.

Greenhouse, Lever, Ashby, Workable and Pinpoint give the text of every ad at once. SmartRecruiters,
Workday, BambooHR and the boards of ``hosted_boards`` and ``page_boards`` need one request per ad,
so only the ads most likely to name software are opened. The Breezy list has titles and no ad text,
and the answer says so.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from difflib import get_close_matches
from functools import cache
from html import unescape
from importlib import resources
from time import monotonic
from typing import Any, Literal, cast
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import BaseModel, Field, JsonValue, ValidationError, model_validator

from pergamon import mappers_jobs
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    InvalidOptions,
    PergamonError,
    ResourceNotFound,
    UpstreamError,
    UpstreamResponseTooLarge,
)
from pergamon.http import HttpGateway, HttpResult, note_unread
from pergamon.primitive_utils import parse_datetime, string_value
from pergamon.primitives import JobPosting, Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.hosted_boards import HostedBoard, OracleBoard, UkgBoard
from pergamon.providers.job_boards import Board as SiteBoard
from pergamon.providers.job_boards import FoundBoards, board_row, find_boards, site_name
from pergamon.providers.job_search import EmployersHiring, JobSites
from pergamon.providers.jobs import (
    AshbyAdapter,
    GreenhouseAdapter,
    LeverAdapter,
    SmartRecruitersAdapter,
    WorkableAdapter,
    WorkdayAdapter,
)
from pergamon.providers.jobs_extra import BambooHRAdapter, BreezyAdapter, PinpointAdapter
from pergamon.providers.page_boards import BOARDS, avature_account, board_address

Board = Literal[
    "greenhouse",
    "lever",
    "ashby",
    "smartrecruiters",
    "workable",
    "workday",
    "breezy",
    "pinpoint",
    "bamboohr",
    "paylocity",
    "adp",
    "oracle",
    "ukg",
    "successfactors",
    "teamtailor",
    "jazzhr",
    "careerplug",
    "paycom",
    "avature",
]
Category = Literal[
    "siem",
    "log_pipeline",
    "security_automation",
    "outsourced_monitoring",
    "endpoint",
    "vulnerability",
    "cloud_security",
    "identity",
    "network_email",
    "compliance",
    "monitoring",
    "service_desk",
    "health_records",
    "accounting",
    "erp",
    "shop_erp",
    "millwork",
    "hotel_accounting",
    "hotel_reservations",
    "property_management",
    "vacation_rental",
    "construction",
    "field_service",
    "shop_repair",
    "moving_waste",
    "flooring_food",
    "restaurant",
    "contracts",
    "trucking",
    "plant_quality",
    "language_services",
]
_FILE = "job_tools_patterns.json"
_LIST_URL = f"https://github.com/MarkLernReBar/pergamon/blob/main/src/pergamon/data/{_FILE}"
_LICENSE = "Public job-board data. The ads belong to the employer and its content terms apply."
# These need one request per ad. The time limit keeps a first call under 15 seconds.
_ONE_BY_ONE = ("smartrecruiters", "workday", "bamboohr", *BOARDS)
_SECONDS = 11.0
_LISTING_PAGES = 5
_LEVER_PAGES = 10
_LEVER_AT_ONCE = 4
_BOARD_BYTES = 100_000_000  # A board of 3,600 ads was 43 MB in December 2026.
_PAGE_SIZE = 100
_WORKDAY_PAGE = 20
_WORKDAY_SEARCHES = 8
_NEAR_CHARS = 150
_LONG_SENTENCE = 500
_MOST_NAMES = 10

HOW_NAMED = {
    "used_here": "The ad says the employer uses it, or gives work to do in it.",
    "experience_asked": "The ad asks for experience with it. That is a sign of use, not proof.",
    "one_option": "The ad gives it as one choice in a list, so it may not be the one in use.",
    "named_only": "The ad names it without showing that this employer uses it.",
}
_RANK = {kind: rank for rank, kind in enumerate(HOW_NAMED)}


class ToolsMentioned(BaseModel, extra="forbid", str_strip_whitespace=True):
    company: str | None = Field(
        default=None,
        min_length=2,
        max_length=200,
        description=(
            "The company's website, such as example.com. Its job board is then found from its "
            "careers page. A company name also works when a board carries it, but a website is "
            "safer. Leave account and board out."
        ),
    )
    account: str | None = Field(
        default=None,
        min_length=1,
        max_length=400,
        description=(
            "The employer's name in its job board address, such as acme in "
            "boards.greenhouse.io/acme. You can paste the whole address and leave board out. For "
            "Workday use the address or tenant.wd5/site."
        ),
    )
    board: Board | None = Field(
        default=None, description="The job board. Not needed when account is a full address."
    )
    categories: list[Category] = Field(
        default_factory=list,
        max_length=31,
        description=(
            "Look for the products in these categories. Names under products are added to them."
        ),
    )
    products: list[str] = Field(
        default_factory=list,
        max_length=20,
        description=(
            "Look for these products, such as Splunk or M3. Any categories are added to them. "
            "tools.list shows every name."
        ),
    )
    mentions: int = Field(
        default=2, ge=1, le=10, description="The most sentences to show for each product."
    )
    max_ads: int = Field(
        default=30,
        ge=1,
        le=100,
        description=(
            "The most ads to open on SmartRecruiters, Workday, BambooHR, Paylocity, ADP, "
            "Oracle, UKG, SuccessFactors, JazzHR, CareerPlug, Paycom and Avature, which need one "
            "request per ad. The other boards are read whole."
        ),
    )
    skip_ads: int = Field(
        default=0, ge=0, le=2_000, description="Ads to pass over on those boards."
    )

    @model_validator(mode="after")
    def _one_employer(self) -> ToolsMentioned:
        if (self.company is None) == (self.account is None):
            raise ValueError("Give company, or account with its board")
        if self.company and self.board:
            raise ValueError("board goes with account. Leave it out with company")
        return self


class BoardsFind(BaseModel, extra="forbid", str_strip_whitespace=True):
    company: str = Field(
        min_length=2,
        max_length=200,
        description=(
            "The company's website, such as example.com. Its careers page is opened for the link "
            "to the board. A company name is looked up on Greenhouse, Ashby and Lever."
        ),
    )


class ToolsList(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None, max_length=100, description="Part of a product or vendor name."
    )
    category: Category | None = None
    limit: int = Field(default=800, ge=1, le=1_000)


# The pattern file


@dataclass(frozen=True, slots=True)
class _Product:
    name: str
    vendor: str
    category: str
    does: str  # Expensify and BambooHR share a category, but one does not replace the other.
    names: tuple[str, ...]
    pattern: re.Pattern[str]
    words: frozenset[str]  # A sentence without any of these cannot match.
    near: re.Pattern[str] | None
    ad_near: re.Pattern[str] | None
    not_near: re.Pattern[str] | None
    near_only: bool  # "Experience with Vault" is not enough. A word from near must be there.
    not_first: bool
    is_city: bool  # "Palo Alto office" says nothing about firewalls.
    place_name: bool  # Newspapers, streets and squares carry this word too.
    caution: str | None
    caution_unless: re.Pattern[str] | None
    sellers: frozenset[str]


@dataclass(frozen=True, slots=True)
class _Employer:
    kind: str
    says: str
    name: re.Pattern[str]
    text: re.Pattern[str]
    often: re.Pattern[str] | None  # Too common a phrase to count when only a few ads have it.


def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.casefold())


_ENDINGS = re.compile(
    r"\b(?:incorporated|inc|llc|ltd|limited|corporation|corp|company|co|gmbh|plc|careers?|jobs|"
    r"hq|software|systems)\b"
)


def _company_key(name: str) -> str:
    """Splunk, Splunk Inc. and splunk-careers are one company."""
    words = _ENDINGS.sub(" ", re.sub(r"[^a-z0-9]+", " ", name.casefold()))
    return _key(words) or _key(name)


@cache
def _data() -> dict[str, Any]:
    path = resources.files("pergamon.data").joinpath(_FILE)
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _near(kind: str | None) -> re.Pattern[str] | None:
    return re.compile(rf"(?<!\w)(?:{_data()['near'][kind]})(?!\w)", re.I) if kind else None


def _name_pattern(names: Iterable[str], row: dict[str, Any]) -> re.Pattern[str]:
    """``cased`` also takes capitals. ``exact`` does not, so a ZIP code is not the Zip product."""
    capitals = row.get("cased") is True
    spellings = {n for name in names for n in ((name, name.upper()) if capitals else (name,))}
    options = "|".join(
        r"[\s-]?".join(re.escape(part) for part in re.split(r"[\s-]", name))
        for name in sorted(spellings, key=lambda n: (-len(n), n))
    )
    # Not splunk.com, not an email address and not Elastic Load Balancing.
    after = "".join(rf"|\W{{0,2}}{re.escape(word)}\b" for word in row.get("not_next", ()))
    before = "".join(rf"(?<!\b{re.escape(word)}[\s-])" for word in row.get("not_prev", ()))
    # A raised figure is a version or a footnote, as in JobBOSS\u00b2.
    ending = rf"(?![^\W\u00b9\u00b2\u00b3]|\.(?:com|io|net|org|ai)\b{after})"
    return re.compile(rf"(?<![\w@]){before}(?:{options}){ending}", 0 if "cased" in row else re.I)


@cache
def _products() -> tuple[_Product, ...]:
    found = []
    for category, group in _data()["categories"].items():
        for row in group["products"]:
            names = tuple(row.get("names", [row["name"]]))
            words = {w.casefold() for w in row.get("words", ())}
            for name in () if words else names:
                parts = re.findall(r"\w+", name.casefold())
                words |= {parts[0], "".join(parts), "".join(parts[:2])}
            # A company called Archer or Vault need not be the one that sells the product.
            sellers = [row["vendor"], *row.get("sellers", ())]
            sellers += [] if "near" in row or "ad_near" in row else names
            pattern = (
                re.compile(row["pattern"], re.I) if "pattern" in row else _name_pattern(names, row)
            )
            found.append(
                _Product(
                    name=row["name"],
                    vendor=row["vendor"],
                    category=category,
                    does=row.get("does", category),
                    names=names,
                    pattern=pattern,
                    words=frozenset(words),
                    near=_near(row.get("near")),
                    ad_near=_near(row.get("ad_near")),
                    not_near=_near(row.get("not_near")),
                    near_only="near_only" in row,
                    not_first="not_first" in row,
                    is_city="is_city" in row,
                    place_name="place_name" in row,
                    caution=row.get("caution"),
                    caution_unless=_near(row.get("caution_unless")),
                    sellers=frozenset(map(_company_key, sellers)),
                )
            )
    return tuple(found)


@cache
def _by_word() -> dict[str, list[_Product]]:
    index: dict[str, list[_Product]] = {}
    for product in _products():
        for word in product.words:
            index.setdefault(word, []).append(product)
    return index


@cache
def _employers() -> tuple[_Employer, ...]:
    return tuple(
        _Employer(
            row["kind"],
            row["says"],
            re.compile(row["name"], re.I),
            re.compile("|".join(row["text"]), re.I),
            re.compile("|".join(row["often"]), re.I) if "often" in row else None,
        )
        for row in _data()["employers"]
    )


def _pick_products(wanted: Sequence[str]) -> set[str]:
    """The list's own names for what was asked. An unknown name is an error, not an empty answer."""
    known: dict[str, set[str]] = {}
    for product in _products():
        for name in (product.name, *product.names):
            known.setdefault(_key(name), set()).add(product.name)
    picked: set[str] = set()
    for name in wanted:
        if _key(name) not in known:
            close = get_close_matches(_key(name), known, 3, 0.75)
            hint = sorted({each for key in close for each in known[key]})
            raise InvalidOptions(
                f"{name} is not on the product list."
                + (f" Did you mean {' or '.join(hint)}?" if hint else "")
                + " Call tools.list to see every name."
            )
        picked |= known[_key(name)]
    return picked


# Board names and addresses

_LANGUAGE = re.compile(r"[a-z]{2}(?:-[A-Za-z]{2})?")
_WORKDAY = re.compile(
    r"([a-z0-9-]+)\.wd(\d{1,3})(?:\.myworkday(?:jobs|site)\.com)?/(?:[a-z]{2}-[A-Za-z]{2}/)?([\w-]+)"
)
_SUBDOMAIN_BOARDS = {
    "breezy.hr": "breezy",
    "pinpointhq.com": "pinpoint",
    "bamboohr.com": "bamboohr",
    "workable.com": "workable",
}
_PATH_BOARDS = {
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "boards-api.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever",
    "api.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby",
    "api.ashbyhq.com": "ashby",
    "careers.smartrecruiters.com": "smartrecruiters",
    "jobs.smartrecruiters.com": "smartrecruiters",
    "api.smartrecruiters.com": "smartrecruiters",
    "apply.workable.com": "workable",
}
_PATH_WORDS = frozenset(
    "v0 v1 v3 api boards embed postings posting-api job-board companies company widget accounts "
    "oneclick-ui job_app".split()
)
# Boards that are asked for a name. Workable soon limits such calls, so it is left out.
_BOARD_HOMES = {
    "greenhouse": "job-boards.greenhouse.io",
    "ashby": "jobs.ashbyhq.com",
    "lever": "jobs.lever.co",
}
_SHARED_HOSTS = frozenset("jobs app www api apply help support".split())
_ADDRESSES = (
    "Give the address of a board on Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Workday, "
    "Breezy, Pinpoint, BambooHR, Paylocity, ADP, Oracle, UKG, Teamtailor, JazzHR, CareerPlug, "
    "Paycom or Avature, or give board and account. A SuccessFactors or Avature site can stand at "
    "the company's own address, so give board and that address. To start from the company's "
    "website, use company."
)


def _read_address(address: str) -> tuple[str, str]:
    """The board and account in a pasted address. The address itself is never requested."""
    try:
        url = urlsplit(address if "://" in address else f"https://{address}")
    except ValueError as exc:
        raise InvalidOptions(f"{address} is not a web address. {_ADDRESSES}") from exc
    host = (url.hostname or "").removeprefix("www.")
    path = [unquote(part) for part in url.path.split("/") if part]
    if ".eu." in host:
        raise InvalidOptions(f"{host} is a separate European service that no reader covers yet.")
    if hosted := board_address(host, path, parse_qs(url.query)):
        return hosted
    if host.endswith((".myworkdayjobs.com", ".myworkdaysite.com")):
        if path[:2] == ["wday", "cxs"]:
            path = path[3:]
        path = [part for part in path if not _LANGUAGE.fullmatch(part)]
        if path[:1] == ["recruiting"] and len(path) > 2:
            return "workday", f"{path[1]}.{host.split('.')[0]}/{path[2]}"
        if path and re.fullmatch(r"[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com", host):
            return "workday", f"{'.'.join(host.split('.')[:2])}/{path[0]}"
        raise InvalidOptions("A Workday address needs its site name, as in tenant.wd5/site.")
    if board := _PATH_BOARDS.get(host):
        query = parse_qs(url.query).get("for")
        names = query or [part for part in path if part not in _PATH_WORDS]
        if names and names[0] != "j":  # apply.workable.com/j/ABC names the ad, not the employer.
            return board, names[0]
        raise InvalidOptions(f"That {board} address has no employer name in it.")
    name, _, rest = host.partition(".")
    if board := _SUBDOMAIN_BOARDS.get(rest):
        if name in _SHARED_HOSTS:
            raise InvalidOptions(f"{host} is shared by every employer. Give board and account.")
        return board, name
    raise InvalidOptions(f"{host or address} is not a job board this tool can read. {_ADDRESSES}")


def _board_and_account(options: ToolsMentioned) -> tuple[str, str]:
    board: str = options.board or ""
    account = (options.account or "").strip("/ ")
    if board in ("", "workday") and _WORKDAY.fullmatch(account.casefold()):
        board = "workday"
        account = account.replace(".myworkdayjobs.com", "")
    elif board in ("", "oracle") and OracleBoard.account.fullmatch(account):
        board = "oracle"
    elif board in ("", "ukg") and UkgBoard.account.fullmatch(account):
        board = "ukg"
    elif board == "successfactors":
        account = urlsplit(account if "://" in account else f"https://{account}").hostname or ""
    elif board == "avature":
        account = avature_account(account)
    elif "://" in account or "." in account or "/" in account:
        found, account = _read_address(account)
        if board and board != found:
            raise InvalidOptions(f"That is a {found} address, not {board}. Leave board out.")
        return found, _as_board_writes(found, account)
    elif not board:
        raise InvalidOptions(f"{account} alone does not say which job board to read. {_ADDRESSES}")
    # A typed Lever name is mostly right in small letters. An address keeps its own.
    return board, account.casefold() if board == "lever" else _as_board_writes(board, account)


def _as_board_writes(board: str, account: str) -> str:
    """Only some boards tell capitals from small letters."""
    keeps = ("ashby", "lever", "smartrecruiters", "workday", *BOARDS)
    return account if board in keeps else account.casefold()


# Ads as sentences


@dataclass(slots=True)
class _Ad:
    job: JobPosting
    department: str | None
    lines: list[tuple[str, str]]  # The heading above and the sentence. The job title is first.
    has_text: bool
    text: str = ""  # Without benefits, which name medical care and vacations in any ad.
    unsure: dict[str, str] = field(default_factory=dict)  # Product and sentence, not counted.


_DROP = re.compile(r"<(script|style)\b.*?</\1\s*>|<!--.*?-->", re.I | re.S)
_BULLET = re.compile(r"<li\b[^>]*>", re.I)
_BREAK = re.compile(
    r"</?(?:p|div|br|ul|ol|li|h[1-6]|table|tbody|tr|td|th|section|article|header|footer|hr|dl|dt|"
    r"dd|blockquote)\b[^>]*>",
    re.I,
)
_TAG = re.compile(r"</?[a-z][^>]*>", re.I)
_BULLET_SIGN = re.compile(r"^\s*(?:[•·▪●◦‣*–—-]|\d{1,2}[.)])\s+")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[\"'(\[A-Z0-9])|\s+[•▪●◦‣]\s*")
_NOT_AN_END = re.compile(
    r"(?:^|[\s(])(?:e\.g|i\.e|vs|inc|ltd|corp|sr|jr|dr|mr|ms|st|no|approx|incl|u\.s|p\.m|a\.m|"
    r"(?-i:[JD]))\.$",  # J. D. Edwards.
    re.I,
)

_HEADING = re.compile(
    r"requir|qualif|must|skills|experience|nice to have|bonus|preferred|about|who you|what you|"
    r"you(?:'ll|\u2019ll| will)|looking for|responsib|\bdut(?:y|ies)\b|\brole\b|functions|"
    r"stack|tools|software|systems|benefits|perks|we offer|compensation|salary|pay\b|location|"
    r"summary|overview|why |our |day.to.day|stand ?out|^(?:you )?have an?\b",
    re.I,
)


def _sentences(heading: str, raw: str) -> list[tuple[str, str]]:
    text = _BREAK.sub("\n", _BULLET.sub("\n• ", _DROP.sub(" ", raw)))
    text = unescape(_TAG.sub("", text))
    text = re.sub(r"[\u200b\u200c\u200d\ufeff\u00ad]", "", text)
    found = []
    waiting = False
    for line in text.splitlines():
        bullet = bool(_BULLET_SIGN.match(line)) or line.strip() == "•" or waiting
        line = " ".join(_BULLET_SIGN.sub("", line).split())
        if line in {"", "•"}:
            waiting = bullet  # <li><p>text</p></li> puts the text on the next line.
            continue
        waiting = False
        pieces: list[str] = []
        for piece in _SENTENCE.split(line):
            if pieces and _NOT_AN_END.search(pieces[-1]):
                pieces[-1] += f" {piece}"
            elif piece.strip():
                pieces.append(piece.strip())
        found += [(heading, piece) for piece in pieces]
        words = len(line.split())
        if (line.endswith(":") and words <= 25) or (
            not bullet
            and words <= 8
            and line[-1] not in ".!?;,"
            and ": " not in line  # "Security tools: Snyk, Okta" is an item under a heading.
            and _HEADING.search(line)
        ):
            heading = line.rstrip(":")
    return found


def _text(value: JsonValue | None) -> str:
    return value if isinstance(value, str) else ""


def _record(value: JsonValue | None) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}


def _records(value: JsonValue | None) -> list[dict[str, JsonValue]]:
    return [each for each in value if isinstance(each, dict)] if isinstance(value, list) else []


def _name_of(value: JsonValue | None) -> str | None:
    return string_value(_record(value).get("name")) or (string_value(value) if value else None)


def _parts(board: str, row: dict[str, JsonValue]) -> tuple[str | None, list[tuple[str, str]]]:
    """The department and the text blocks of one ad, each with its published heading."""
    if board == "greenhouse":
        names = [_name_of(each) for each in _records(row.get("departments"))]
        return ", ".join(n for n in names if n) or None, [("", unescape(_text(row.get("content"))))]
    if board == "lever":
        kind = _record(row.get("categories"))
        blocks = [("", _text(row.get("description")) or _text(row.get("descriptionPlain")))]
        blocks += [
            (_text(each.get("text")), _text(each.get("content")))
            for each in _records(row.get("lists"))
        ]
        blocks.append(("", _text(row.get("additional")) or _text(row.get("additionalPlain"))))
        return string_value(kind.get("department")) or string_value(kind.get("team")), blocks
    if board == "ashby":
        html = _text(row.get("descriptionHtml")) or _text(row.get("descriptionPlain"))
        return string_value(row.get("department")) or string_value(row.get("team")), [("", html)]
    if board == "smartrecruiters":
        sections = _record(_record(row.get("jobAd")).get("sections"))
        blocks = [
            (_text(each.get("title")), _text(each.get("text")))
            for each in map(_record, sections.values())
        ]
        return string_value(_record(row.get("department")).get("label")), blocks
    if board == "workday":
        return None, [("", _text(_record(row.get("jobPostingInfo")).get("jobDescription")))]
    if board == "pinpoint":
        department = row.get("department") or _record(row.get("job")).get("department")
        return _name_of(department), [
            (_text(row.get(f"{name}_header")), _text(row.get(name)))
            for name in (
                "description",
                "key_responsibilities",
                "skills_knowledge_expertise",
                "benefits",
            )
        ]
    if board == "bamboohr":
        return string_value(row.get("departmentLabel")), [("", _text(row.get("description")))]
    return _name_of(row.get("department")), [
        (name if name != "description" else "", _text(row.get(name)))
        for name in ("description", "requirements", "benefits")
    ]


_BENEFITS = re.compile(
    r"\b(?:insurance|401\s?\(?k|dental|vision|time off|pto|leave|benefits|perks|wellness|fsa|hsa|"
    r"stipends?|premiums?|holidays?|medical conditions?|disabilit\w+|veterans?|accommodations?|"
    r"vacation (?:days?|time|policy|pay))\b",
    re.I,
)
_BENEFITS_HEADING = re.compile(r"\b(?:benefits|perks|compensation|rewards|we offer|pay)\b", re.I)


def _make_ad(board: str, job: JobPosting) -> _Ad:
    department, blocks = _parts(board, job.attributes)
    body = [line for heading, raw in blocks for line in _sentences(heading.strip(" :"), raw)]
    work = [
        sentence
        for heading, sentence in body
        if not _BENEFITS_HEADING.search(heading) and not _BENEFITS.search(sentence)
    ]
    text = "\n".join([job.title, *work])
    return _Ad(job, department, [("", job.title), *body], bool(body), text)


# How a sentence names a product

# Capitalised names on the way to the one that is read, as in "at Okta, Vanta and Snyk".
_CAPITALS = r"[a-z]?[A-Z0-9][\w.+&-]*(?: [A-Z0-9][\w.+&-]*){0,3}"
_LIST = rf"(?-i:(?:{_CAPITALS}(?:,? (?:and|or|&) |, ?| ?/ ?)){{0,8}})"
_ASKS = re.compile(
    r"(?<!customer )(?<!user )(?<!guest )(?<!patient )(?<!employee )(?<!client )"
    r"\bexperiences?\b(?! (?:platforms?|designers?|teams?|layer)\b)|"
    r"\b(?:experienced|proficien\w+|knowledge|knows?|familiar\w*|skills?|skilled|"
    r"certifi(?!cates?\b)\w+|"  # Filing certificates of insurance is work.
    r"expertise|(?<!matter )expert|understanding|(?<!\band )years of|"
    r"years?['\u2019]? experience|\d\+? (?:or more )?years?|background|ability to|hands-on|"
    r"must|(?<!\ball )(?<!\bany )(?<!\bensure )(?<!\bensuring )(?<!\bcomplete )"
    r"(?<!\bcompleting )required|requires?|"
    r"preferred|preferably|a plus|bonus|nice to have|desired|desirable|exposure|"
    r"fluen\w+|competen\w+|comfortable|(?:solid|strong|working|good|firm) grasp|"
    r"trained (?:in|on|with)|track record|degree|"
    r"ideal candidate)\b|^\W*(?:[\w-]+ ){0,3}requirements?\b",
    re.I,
)
_ASKS_HEADING = re.compile(
    r"(?<!data )(?<!integration )requir|qualif|you(?:'ll|\u2019ll)? (?:have|need|bring)|"
    r"looking for|must|skills|"
    r"(?<!customer )(?<!guest )(?<!resident )(?<!community )(?<!patient )(?<!employee )"
    r"(?<!tenant )(?<!member )(?<!client )(?<!people )experience|"
    r"nice to have|bonus|preferred|plus\b|about you\b|who you are|ideal|competenc|knowledge|"
    r"stand ?out|^(?:you )?have an?\b|"
    r"understanding|proficien|familiar|expertise",
    re.I,
)
# "Create a welcoming experience" is work to do. "Experience" alone is a requirement.
_TASK_HEADING = re.compile(
    r"^(?:create|build|deliver|drive|improve|own|lead|shape|elevate|enhance|support|design|define|"
    r"manage|run|grow|protect) (?:an?|the|our|your)\b",
    re.I,
)
_USES_HEADING = re.compile(
    r"\bour (?:[\w-]+ ){0,3}(?:stack|tools?|toolset|systems?|software|environment|technolog\w+)\b|"
    r"\b(?:tech(?:nology|nical)?|security|software) stack\b|\b(?:tools|systems|software|tech\w*) "
    r"(?:that )?(?:we|you(?:'ll|\u2019ll| will)?) (?:use|work)|\bwhat we use\b|"
    r"\b(?:tools|systems|software|platforms) to use\b|"
    r"^(?:relevant|core|key|primary|company) (?:tools|systems|software|platforms|technolog\w+)\b"
    r"(?:(?: and| &|,|/) ?(?:tools|systems|software|platforms|technolog\w+)\b)*$",
    re.I,
)
_DUTY_HEADING = re.compile(
    r"responsib|\bdut(?:y|ies)\b|day.to.day|"
    r"what you(?:'ll|\u2019ll| will) "
    r"(?!(?:need|bring|have|get|gain|love|learn|enjoy|receive|find)\b)|"
    r"\byou will\b|in this role|the role|(?:daily|your) impact|impact you|"
    r"essential functions|accountabilit",
    re.I,
)
_TO_STOP = r"(?:[^.;]|\.(?=\w))"  # Up to the end of a sentence. Node.js is not the end of one.
_WE_USE = re.compile(
    r"\b(?:we|company|teams?|department|office|clinic|hospital|hotel|restaurant|shop|plant|"
    r"properties|property|locations?) (?:(?:currently|also|all|primarily|mainly|now) )?"
    r"(?:uses?|using|runs?|"
    r"rel(?:y|ies) on|operates?|operate on|leverages?|utili[sz]es?|standardi[sz]ed on|"
    r"ship|send|store|"
    r"track|manage|monitor|host|log|(?:is|are) on|(?:is|are) built on|"
    r"(?:is|are) (?:live|moving) (?:on|to)|moved to)\b|"
    r"\b(?:data|records|information) (?:[\w-]+ ){0,4}(?:lives?|sits?) (?:in|on|across)\b|"
    rf"\bour {_TO_STOP}{{0,90}}\b(?:process(?:es)?|stack|systems?|tools?|toolset|infrastructure|"
    r"workflows|operations) (?:spans?|includes?|consists? of|runs? (?:on|through)|lives? in)\b",
    re.I,
)
_OUR_BEFORE = re.compile(
    r"\b(?:our|(?:the )?company['\u2019]s) (?!ideal|candidate|"
    r"(?:clients?|customers?|partners?|investors?|competitors?)\b)"
    rf"{_TO_STOP}{{0,70}}$",
    re.I,
)
# After a break, "Cerner experience is a plus" is no longer about what is in use.
_BREAK_IN = re.compile(r"[;,\u2013\u2014]| (?:and|but) ")
_ASKED_AFTER = re.compile(
    r"^\s+(?:[A-Z]\w*\s+)?(?:experience|knowledge|proficiency|skills?|certifi\w+|expertise|"
    r"familiarity)\b|^\s+(?:(?:is|are|would be)\s+)?(?:an? )?(?:\w+ )?"
    r"(?:plus|preferred|bonus|required|desired|helpful|nice to have)\b"
)
_IN_USE_AFTER = re.compile(
    r"^[^.;]{0,30}\b(?:is|are|as) (?:our|the (?:company|firm|hotel|clinic|system) \w+|in use|used)"
    r"\b",
    re.I,
)
_DUTY = re.compile(
    r"^(?:(?-i:[A-Z])[\w&/ -]{2,40}: )?"  # "Record keeping: Maintain service history in ..."
    r"(?:(?:you(?:'ll|\u2019ll| will)|(?:the|this) (?:[\w-]+ ){1,4}will|will|responsible for|"
    r"(?:the|this) (?:role|position|job)|"
    r"responsibilities include) (?:be )?(?:responsible for )?)?(?:\w+ly )?(?:help |assist with )?"
    r"(?:(?:administ|maint|monit|engin|ent|discov)er\w*|maintain\w*|manag\w+|operat(?:e|ing)|"
    r"configur\w+|tun(?:e|ing)|optimi[sz]\w+|own(?:ing)?|monitor(?:ing)?|support(?:ing)?|"
    r"us(?:e|ing)|utili[sz]\w+|leverag\w+|work(?:ing)?|process(?:ing)?|updat\w+|run(?:ning)?|"
    r"set(?:ting)? up|verif\w+|issu(?:e|ing)|book(?:ing)?|serv(?:e|ing) as|"
    r"generat\w+|post(?:ing)?|reconcil\w+|prepar\w+|creat\w+|build(?:ing)?|develop(?:ing)?|"
    r"design(?:ing)?|writ(?:e|ing)|implement(?:ing)?|deploy(?:ing)?|integrat\w+|"
    r"troubleshoot(?:ing)?|lead(?:ing)?|overs(?:ee|eeing)|perform(?:ing)?|document(?:ing)?|"
    r"track(?:ing)?|schedul\w+|respond(?:ing)?|investigat\w+|triag\w+|analy[sz]\w+|review(?:ing)?|"
    r"ensur\w+|coordinat\w+|record(?:ing)?|input(?:ting)?|log(?:ging)?|dispatch(?:ing)?|"
    r"complet\w+|upload(?:ing)?|pull(?:ing)?|act as|onboard(?:ing)?|handl\w+|"
    r"mov(?:e|ing)|conver(?:t|ting)|retir(?:e|ing)|"
    r"execut\w+|conduct(?:ing)?|automat\w+|migrat\w+|upgrad\w+|replac\w+|transition\w*|"
    r"appl(?:y|ying) (?:cash|payments?)|"
    r"program(?:ming)?|draft(?:ing)?|produc\w+|audit(?:ing)?|cod(?:e|ing)|check(?:ing)?)\b",
    re.I,
)
_NOT_BEFORE = re.compile(
    r"\b(?:do not|don't|don\u2019t|does not|doesn't|never|no longer|"
    r"not(?! only| limited)) (?:\w+ ){0,3}$|"
    r"\bno (?:prior |previous |specific )?$|\bother than $",
    re.I,
)
_NOT_AFTER = re.compile(
    r"^[^.,;]{0,30}\b(?:is|are) not (?:required|needed|necessary|used)\b|"
    r"^[^.,;]{0,30}\bnot (?:required|needed|necessary)\b",
    re.I,
)
_LIKENESS = re.compile(r"^[-\u2010\u2011](?:style|like|class|type)\b", re.I)
_WANTED = re.compile(
    r"\b(?:plus|preferred|preferable|helpful|desired|desirable|useful|beneficial|bonus|advantage|"
    r"nice to have|welcome|great|ideal|valued|an? (?:big |strong |huge )?asset)\b",
    re.I,
)
_FOR_CLIENTS = re.compile(
    rf"\b(?:clients?|customers?)(?:'s?|\u2019s?|s['\u2019])\s+(?:[\w-]+ ){{0,4}}\(?{_LIST}$|"
    rf"\b(?:client|customer)-(?:provided|owned|supplied) (?:[\w-]+ ){{0,3}}\(?{_LIST}$|"
    r"\b(?:clients?|customers?) (?:will )?(?:provides?|supplies|supply) (?:an? |the )?$|"
    r"\b(?:clients?|customers?) in (?:connecting|setting up|configuring)\b|"
    r"\b(?:client|customer) (?:erp|ehr|emr|tms|wms|pms|accounting|source|legacy|existing)\b"
    rf"(?: [\w-]+){{0,2}}(?: \(?(?:e\.g\.,?|such as|like|including))? ?\(?{_LIST}$|"
    r"\b(?:for|across) (?:our |multiple |various |several |many |external )*"
    r"(?:clients|customers)\b(?! success| service)|"
    r"\b(?:clients?|customers?) (?:through|across)\b|"
    r"\b(?:client|customer) (?:environments?|sites?|engagements?|deployments?|implementations?)\b|"
    r"\b(?:clients?|customers?) (?:(?:who|that) (?:use|run|have|need|rely|work)|(?:to )?"
    r"(?:migrat|mov|switch|transition|adopt|deploy|implement|us)(?:e|es|ing|ion)?)\b|"
    r"\b(?:migrat|mov|switch|transition|convert|bring|help|get)\w* (?:[\w-]+ ){0,2}"
    r"(?:clients?|customers?) (?:off|from|away|onto)\b|"
    rf"(?<!\binternal )\b(?:clients?|customers?) (?:with|on) {_LIST}$",
    re.I,
)
_SERVES_CLIENTS = re.compile(
    rf"^\W{{0,3}}(?:(?:and|or) )?{_LIST}(?:[a-z]?[A-Z0-9][\w.-]*,? ){{0,3}}"
    r"(?:(?:environments?|deployments?|instances?|platforms?|systems?) )?"
    r"(?:for|across|on behalf of) (?:our |multiple |various |several |many |external )*"
    r"(?:clients|customers)\b(?! success| service)",
)
# The name of a company, such as a customer, investor, rival or past employer.
_KINDS = r"(?:tools?|tooling|toolset|systems?|platforms?|software|applications?|apps?|solutions?)"
_AS_COMPANY = re.compile(
    rf"\b(?:compan(?:y|ies)|brands|firms|startups|orgs?|organi[sz]ations|vendors?) "
    rf"\((?:ex\W+|e\.g\W+|such as |like |including )?{_LIST}$|"
    r"\b(?:used|trusted|backed|loved|chosen|funded|founded) by (?!(?:our|us|you|all|staff|the "
    r"(?:team|staff|company|business))\b)[^.;]*$|"
    r"\b(?!(?:look|proficien|skill|expert|good|adept|great|excel|better)\w* )[\w'\u2019]+ at "
    rf"{_LIST}$|"
    r"\b(?:former\w*|ex-\w+|alumni|veterans|found(?:ers?|ed)|raised|(?:team|founders|we) "
    rf"(?:includes?|comes?|came|hail)) (?:[^.;]{{0,80}} )?(?:of|from) {_LIST}$|"
    rf"\bformer {_LIST}$|"
    r"\b(?:investors?|backers?|customers?|clients?|partners?|competitors?|rivals?|brands|firms|"
    rf"compan(?:y|ies)(?! {_KINDS}\b)),? (?:[\w-]+ )?"
    rf"(?:include|including|are|like|such as)\b[^.;]{{0,40}} {_LIST}$|"
    r"\b(?:background|experience|work\w*|career|tenure) at (?:(?!\b(?:us(?:e|es|ing)|with|on|runs?|"
    r"running)\b)[^.;]){0,120}\b(?:such as|like|including|for example|e\.g\.),? "
    rf"{_LIST}$|"
    rf"\bpartner(?:ship)? programs? \([^()]*$|"
    rf"(?<!\bin )\bpartnerships? with {_LIST}$|\b(?:alternatives? to|versus|vs\.?) {_LIST}$|"
    r"\b(?:sell|sold|compet|win|won|position|displac|battl)\w*\b[^.;]{0,60}\b(?:against|with|from) "
    rf"{_LIST}$|\b(?:re)?sell(?:s|ing)? (?:our |the )?{_LIST}$",
    re.I,
)
_LEAD = r"(?:[\w/&-]+,? ){0,5}\(?(?:(?:e\.g\.,?|such as|like|including|for example,?) )?"
_AS_RIVAL = re.compile(
    r"\b(?:competitive (?:landscape|equivalents?|products?|offerings?|platforms?|solutions?|tools?|"
    rf"intelligence|displacements?)|competing|competitors?)\b[^.;]{{0,90}}?\W{_LIST}$|"
    rf"\b(?:sell|sold|compet|win|won|position|displac)\w* against {_LEAD}{_LIST}$",
    re.I,
)
_COMPANY_AFTER = re.compile(
    r"^[^.;]{0,60}\b(?:(?:uses?|trusts?|chooses?|chose|rel(?:y|ies) on) (?:us|our)\b|"
    r"(?:is|are|as) (?:one of |among )?(?:our )?(?:[\w-]+ ){0,2}"
    r"(?:customers?|clients?|investors?|competitors?|backers?)\b)",
    re.I,
)
_CONNECTS = re.compile(
    rf"\b(?:ehr|emr|pos|pms) integrations? \((?:e\.g\.,? |such as )?{_LIST}$|"
    r"\b(?:integrat\w+ (?:with|into|for)|connects (?:to|with)|connectors? (?:for|to)) "
    rf"{_LEAD}{_LIST}$|"
    r"\b(?:integrat|connect)\w* (?:our|the) (?:[\w-]+ ){0,3}(?:products?|platform|apps?|apis?) "
    rf"(?:with|to|into) {_LEAD}{_LIST}$|"
    r"\b(?:integrat|connect)\w*\b[^.;]{0,60}\bthird[- ]party\b[^.;]{0,60}?"
    rf"(?:such as|like|including|\(e\.g\.,?) {_LIST}$",
    re.I,
)
# "Product Manager, SAP Integrations" builds something that is sold.
_SOLD_LINK = re.compile(
    r"\bproduct (?:manager|marketing)\b.*\b(?:integrations?|connectors?)\b", re.I
)
# These lead up to a list, so they say nothing about a name that comes before them.
_CHOICE_BEFORE = re.compile(
    r"\be\.g\b|\bsuch as\b|\bfor example\b|\b(?:one|any) (?:or more )?of\b|\(like |"
    r"\b(?:tool|system|software|platform|solution|provider|vendor|service|product|application|app|"
    r"framework|program)s? like\b|\b(?:may|might|could|can) include\b",
    re.I,
)
# "A degree or equivalent" and "a similar role" say nothing about the software.
_NOT_SOFTWARE = (
    r"(?! (?:[\w-]+ )?(?:experience|degree|combination|education|qualifications?|training|field|"
    r"roles?|positions?|environments?|compan(?:y|ies)|industr(?:y|ies)|years|work|discipline)\b)"
)
_DEGREE = r"(?<!degree or )(?<!diploma or )(?<!ged or )(?<!education or )(?<!cpa or )"
_CHOICE = re.compile(
    rf"\bsimilar\b{_NOT_SOFTWARE}|\betc\b|{_DEGREE}\bequivalent\b{_NOT_SOFTWARE}|"
    r"\bcomparable\b|\band/or\b|\bfor example\W*$|/ ?(?:other|similar)\b",
    re.I,
)
# "You will work across tools such as A, B and C" names what is there, not examples of it.
_WORKS_IN = re.compile(
    r"\byou(?:'ll|\u2019ll| will) (?:use|work (?:across|in|with)) (?:[\w-]+ ){0,4}"
    rf"{_KINDS},? (?:such as|like|including) {_LIST}$|"
    rf"\b(?:core|company(?:['\u2019]s)?|corporate|internal) (?:[\w-]+ ){{0,3}}{_KINDS},? "
    rf"(?:such as|like|including) {_LIST}$|"
    r"\b(?:administering|maintaining|operating|supporting|managing) (?:and \w+ing )?"
    rf"(?:our|the|key|core|critical) (?:[\w-]+ ){{0,3}}{_KINDS},? including {_LIST}$|"
    r"^(?:you(?:'ll|\u2019ll| will) )?(?:help )?(?:administ|maintain|operat|support|manag)\w* "
    r"(?:(?!\b(?:us(?:e|ing)|via|through|with|in|leverag\w+|customers?|clients?)\b)[^.;]){0,120}"
    rf"\b{_KINDS},? (?:such as|like|including) {_LIST}$",
    re.I,
)
_FULL_LIST = re.compile(r"^(?:,| and | & |/)")
_INSTEAD = re.compile(r"\bor\b|\bsimilar\b|\bequivalent\b|\bcomparable\b|\be\.g\b", re.I)
# "Spend platforms (A, B, C)" in a requirement gives examples.
_IN_SET = re.compile(rf"\b{_KINDS} (?:\(|[-\u2013] )(?P<first>[^()]*)$", re.I)
# These do other work, so a list with one of them is not a choice between rivals.
_EVERYDAY = re.compile(
    r"\b(?:slack|jira|confluence|atlassian|salesforce|excel|office|microsoft 365|google workspace|"
    r"zoom|tableau|looker|power ?bi)\b",
    re.I,
)
_OTHER = (
    r"(?:[A-Z0-9][\w.+&/-]*|similar|equivalent(?! experience\b)|"
    r"others?|comparable|another|any|an?|related|like)\b"
)
_OR_AFTER = re.compile(
    rf"^(?:(?:,| and|,? &) ?{_CAPITALS}){{0,8}},? and others\b|"
    rf"^(?:\s[A-Z][\w-]*){{0,2}}(?:\s*[,/]\s*[\w.+&'() -]{{1,40}}){{0,12}}[\s,)]*(?:and/)?\bor\s+"
    rf"(?:Microsoft\s+)?{_OTHER}"
)
_OR_BEFORE = re.compile(r"[A-Z0-9)][\w.+&)-]*,?\s+(?:and/)?or\s+(?:[A-Z]\w+\s+)?$")
_MOVE = r"\b(?:migrat\w*|transition\w*|mov(?:e|ing)|switch\w*|conver(?:t|sion)\w*)\b"
_OLD = (
    r"(?:(?:of|our|the|an?|its|their|all|old|older|legacy|existing|current|aging|outdated|"
    r"homegrown|in-house|on-prem\w*) ){0,4}"
)
# "to invoices in" says where the work is done, so it does not lead up to a system.
_WORDS = r"(?:(?!(?:in|into|using|via|with|on|through|for|by|from|to)\b)[\w-]+ ){0,3}"
_LEAVING = re.compile(
    rf"{_MOVE}[^.;]{{0,60}}\bfrom {_WORDS}{_LIST}$|"
    rf"\b(?:replac\w+|retir\w+|sunset\w*|decommission\w*) {_OLD}{_LIST}$|"
    rf"{_MOVE} (?:off|out|away from) (?:of )?{_OLD}{_LIST}$",
    re.I,
)
_JOINING = re.compile(
    rf"{_MOVE}[^.;]{{0,80}}\bto {_WORDS}$|\breplac\w+ [^.;]{{0,60}}\bwith {_OLD}(?:new )?$",
    re.I,
)
# Moving a guest or an invoice is daily work, not a change of system.
_DAILY = re.compile(
    r"\b(?:mov|conver)\w* .*\b(?:estimates?|quotes?|leads?|loads?|guests?|patients?|residents?|"
    r"customers?|orders?|jobs?|invoices?|files?|photos?|documents?|pdfs?|tickets?|tasks?|payments?|"
    r"entries|laptops?|trucks?|vehicles?|products?|inventory|parts)\b",
    re.I,
)
_THINGS_AFTER = re.compile(
    r"^ (?:units?|devices?|laptops?|licen[cs]es?|sensors?|cameras?|tablets?|hardware|terminals?|"
    r"printers?|batteries|invoices?|records?|tickets?|orders?|jobs?|estimates?|entries|badges?)\b",
    re.I,
)


@dataclass(slots=True)
class _Mention:
    product: _Product
    ad: _Ad
    how: str
    sentence: str
    heading: str
    move: str | None
    reason: str | None
    caution: str | None


_IN_IT = re.compile(
    r"\b(?:in|into|via|through|uses?|using|runs?|(?:runs?|live|is|are|works?|chart) on|"
    rf"experience with) {_LIST}$",
    re.I,
)
# A capitalised everyday word straight after one of these is a product, whatever else is said.
_PLAIN_USE = re.compile(
    r"\b(?:uses?|using|utili[sz](?:e|es|ing)|runs?(?: on)?|rel(?:y|ies) on|(?:rules|detections) in|"
    r"(?:stack|tools?|toolset|systems?|software) (?:includes?|is|are)|"
    rf"experience (?:with|in|using)) {_LIST}$",
    re.I,
)
_PLAIN_ASK = re.compile(r"^ experience\b", re.I)
_NAME_BEFORE = re.compile(
    r"(?:(?<=\S )|(?<=[(\[]))"
    r"(?!(?:With|Uses?|Using|In|And|Or|On|Of|To|Our|Microsoft|Azure|Google)\b)"
    r"[A-Z][a-z][\w'\u2019-]*\s+$"
)
_AFTER_COLON = re.compile(r"[:|]\s+$")
_NAME_AFTER = re.compile(
    r"^ (?:Counsel?ling|Therapy|Wellness|Dental|Group|LLC|Inc|Partners|Capital|Ventures|Holdings|"
    r"Avenue|Ave|Street|St|Road|Rd|Lane|Plaza|Park|School|University|Church|Foundation|Restaurant|"
    r"Cafe|Grill|Resort|Homes|Realty|Media|Trucking|Transport|Brewing|Diagnostics|Airlines?)\b"
)
# "Mop the Breezeway after lunch" is a place. "The Epic team" and "a Toast or Square till" are not.
_THING_BEFORE = re.compile(r"\b(?:the|an?|each|every|this|that|one|your) $", re.I)
_THING_AFTER = re.compile(
    r"^\W*$|^[.;:!?]|^,(?! [A-Z])|^ (?:(?:and|or)\b(?! [A-Z])|(?:in|on|at|of|for|to|by|with|from|"
    r"behind|before|after|as|is|was|while|when|where)\b)"
)
# "Fortify our cloud" is an act, and "Dr. McLeod" is a person.
_ACT_BEFORE = re.compile(r"\b(?:to|will|we|can|must) $", re.I)
_ACT_AFTER = re.compile(r"^ (?:our|your|their|its|each|every|all|the)\b")
_PERSON_BEFORE = re.compile(r"\b(?:Dr|Mr|Mrs|Ms|Prof|Judge)\.? $")
# "Grade P6" and "40 M3" are a level and an amount.
_SIZE_BEFORE = re.compile(r"\b(?:\d+|grade|levels?|band|tier|class) $", re.I)


def _is_everyday(before: str, name: str, after: str) -> bool:
    """Whether a word that is also a product is used here as a plain word or another name."""
    return bool(
        _NAME_AFTER.search(after)
        or _PERSON_BEFORE.search(before)
        or (_THING_BEFORE.search(before) and _THING_AFTER.search(after))
        or (_ACT_BEFORE.search(before) and _ACT_AFTER.search(after))
        or (re.search(r"\d", name) and _SIZE_BEFORE.search(before))
    )


# At the start of a sentence Ramp, Track or Toast is a verb unless it is followed like this.
_NAME_FIRST = re.compile(
    r"^\W*$|^\s*[,/] ?[A-Z]|^ (?:and|or) [A-Z]|^ (?:[A-Z]\w* )?(?:experience|knowledge|skills?|"
    r"proficiency|familiarity|certifi\w+|is an? )\b"
)


def _hits(
    ad: _Ad, heading: str, sentence: str, first: bool, own: frozenset[str] = frozenset()
) -> list[tuple[int, int, _Product]]:
    """Every product a sentence names. The longest name wins where two overlap.

    ``own`` holds everyday words that are also the employer's own name.
    """
    index = _by_word()
    words = re.findall(r"[^\W\u00b9\u00b2\u00b3]+", sentence.casefold())
    seen = dict.fromkeys(p for w in {*words} & index.keys() for p in index[w])
    found: dict[tuple[int, int], _Product] = {}
    unsure: list[tuple[int, int, _Product]] = []
    for product in seen:
        everyday = product.near or product.ad_near
        fits_ad = not product.ad_near or product.ad_near.search(ad.text)
        for match in product.pattern.finditer(sentence):
            start, end = match.span()
            before, after = sentence[:start], sentence[end:]
            if everyday and (match[0].casefold() in own or _is_everyday(before, match[0], after)):
                continue
            opens = (start == 0 and not first) or _AFTER_COLON.search(before)
            if product.not_first and opens and not _NAME_FIRST.search(after):
                continue
            if product.place_name and _NAME_BEFORE.search(before):
                continue
            around = f"{before[-_NEAR_CHARS:]} | {after[:_NEAR_CHARS]} | {heading}"
            if product.not_near and product.not_near.search(around):
                continue
            if product.ad_near:
                said = _IN_IT.search(before)
            elif product.near_only:
                said = None
            else:
                said = _PLAIN_USE.search(before) or _PLAIN_ASK.search(after)
            if fits_ad and (product.near is None or said or product.near.search(around)):
                found[start, end] = product
            elif start and not product.is_city:
                unsure.append((start, end, product))
    for start, end, product in unsure:
        if not any(a < end and start < b for a, b in found):  # M3 in "Infor M3" is settled.
            ad.unsure.setdefault(product.name, _shorten(sentence, start, end))
    return [
        (start, end, product)
        for (start, end), product in sorted(found.items())
        if not any(a <= start and end <= b and (a, b) != (start, end) for a, b in found)
    ]


def _says_use(before: str, after: str) -> bool:
    """Whether the employer says it uses the product, and does not only ask for it."""
    if _IN_USE_AFTER.search(after):
        return True
    ours = _OUR_BEFORE.search(before)
    *_, last = [None, *_WE_USE.finditer(before)]
    for between in (last and before[last.end() :], ours and ours[0]):
        if between is None or _ASKS.search(between):
            continue
        if not (_BREAK_IN.search(between) and _ASKED_AFTER.search(after)):
            return True
    return False


def _how_named(
    heading: str,
    sentence: str,
    start: int,
    end: int,
    rivals: int,
    is_title: bool,
    ours: re.Pattern[str] | None = None,
) -> tuple[str, str | None]:
    """How the words at start:end are named, and the reason when it is only named."""
    opening = sentence[:_LONG_SENTENCE]
    before, after = (
        sentence[max(0, start - _LONG_SENTENCE) : start],
        sentence[end:][:_LONG_SENTENCE],
    )
    sentence = f"{before}{sentence[start:end]}{after}"
    before = ours.sub("our ", before) if ours else before
    not_needed = _NOT_AFTER.search(after)
    # "Preferred but not required" and "not required but a plus" still ask for it.
    wanted = bool(not_needed and _WANTED.search(after[: not_needed.end() + 40].split(".")[0]))
    if _NOT_BEFORE.search(before) or (not_needed and not wanted):
        return "named_only", "The sentence says it is not used or not needed."
    uses = _says_use(before, after)
    if (
        _FOR_CLIENTS.search(before)
        or _SERVES_CLIENTS.search(after)
        or (_FOR_CLIENTS.search(after) and not uses)
    ):
        return "named_only", "The sentence is about systems at clients or customers."
    if _AS_RIVAL.search(before):
        return "named_only", "The sentence is about competing products."
    if _AS_COMPANY.search(before) or _COMPANY_AFTER.search(after):
        return "named_only", "The sentence names the company behind it, not software in use here."
    if (_CONNECTS.search(before) and not _WE_USE.search(before)) or _SOLD_LINK.search(sentence):
        return "named_only", "The sentence is about connecting to it, so others may be the users."
    if _LIKENESS.search(after):
        return "named_only", "The sentence is about products like it."
    if _OR_AFTER.search(after) or _OR_BEFORE.search(before):
        return "one_option", None
    asks = wanted or bool(_ASKS.search(sentence))
    if uses or (not asks and _move(before, after)):
        return "used_here", None
    if (
        not asks
        and not _asks_in(heading)
        and (works := _WORKS_IN.search(before))
        and (_FULL_LIST.search(after) or before.endswith((", ", " and ")))
        and not _INSTEAD.search(works[0] + after)
    ):
        return "used_here", None
    listed = _CHOICE_BEFORE.search(before) or _CHOICE_BEFORE.search(heading)
    if listed or _CHOICE.search(sentence) or _CHOICE.search(heading):
        return "one_option", None
    if not asks and (_USES_HEADING.search(heading) or _USES_HEADING.search(before)):
        return "used_here", None
    if asks or _asks_in(heading):
        # Three or more rival products in a row are examples, not a list of what is in use.
        several = rivals >= 2 or _is_one_of_a_set(before, after)
        return ("one_option" if several else "experience_asked"), None
    given = _DUTY_HEADING.search(heading) or _TASK_HEADING.search(heading)
    if is_title or _DUTY.search(opening) or given:
        return "used_here", None
    return "named_only", None


def _is_one_of_a_set(before: str, after: str) -> bool:
    match = _IN_SET.search(before)
    if match is None:
        return False
    inside = f"{match['first']}{re.split(r'[).;]', after)[0]}"
    return len(re.split(r"[,/]", inside)) >= 3 and not _EVERYDAY.search(inside)


def _asks_in(heading: str) -> bool:
    return bool(_ASKS_HEADING.search(heading)) and not _TASK_HEADING.search(heading)


def _move(before: str, after: str) -> str | None:
    """Whether the words around a name say that the employer is leaving it or moving to it."""
    if _THINGS_AFTER.search(after):
        return None
    for says, pattern in (("moving_to", _JOINING), ("leaving", _LEAVING)):
        if match := pattern.search(before):
            return None if _DAILY.search(match[0]) else says
    return None


def _shorten(sentence: str, start: int, end: int) -> str:
    if len(sentence) <= _LONG_SENTENCE:
        return sentence
    low, high = max(0, start - 200), min(len(sentence), end + 200)
    low = sentence.find(" ", low) + 1 if low else 0
    high = sentence.rfind(" ", end, high) if high < len(sentence) else high
    return f"{'... ' if low else ''}{sentence[low : max(high, end)]}" + (
        " ..." if high < len(sentence) else ""
    )


# Work done for the employer's customers, so the systems in it are often theirs.
_CLIENT_ROLE = re.compile(
    r"\b(?:account executive|sales engineer|"
    r"solutions? (?:\w+ ){0,2}(?:engineer\w*|architect|consultant|manager)|"
    r"pre-?sales|customer (?:success|engineer|activation|onboarding)|"
    r"(?<!leasing )(?<!sales )(?<!housing )(?<!design )(?<!comfort )consultant|consulting|"
    r"professional services|forward deployed|technical account manager|"
    r"implementation (?:\w+ )?(?:manager|specialist|engineer|lead)|manager, implementations?|"
    r"partner (?:engineer|manager|solutions?))\b",
    re.I,
)
# At a software seller these jobs study or connect to systems that its customers run.
_PRODUCT_ROLE = re.compile(
    r"\bintegrations? engineer|\b(?:threat|security|vulnerability) research\w*", re.I
)
_INSIDE_ROLE = re.compile(
    r"\b(?:it|hr|hris|people|finance|financial|business|enterprise|corporate|internal)\b", re.I
)
_CLIENTS = re.compile(r"\b(?:customers?|clients?|prospects?)\b", re.I)
_CLIENT_WORDS = 3
_FOR_THEM = "The job serves customers, so this may be a customer's system."
_FOR_PRODUCT = "The job works on what the employer sells, so this may be a customer's system."


def _mentions(
    ad: _Ad,
    own: frozenset[str] = frozenset(),
    ours: re.Pattern[str] | None = None,
    sells: bool = False,
) -> list[_Mention]:
    """The strongest mention of each product in one ad.

    ``ours`` finds "Acme's tools", which is the same as "our tools".
    """
    best: dict[str, _Mention] = {}
    serves = bool(_SOLD_LINK.search(ad.job.title)) or (
        bool(_CLIENT_ROLE.search(ad.job.title))
        and sum(len(_CLIENTS.findall(line)) for _, line in ad.lines) >= _CLIENT_WORDS
    )
    builds = (
        sells and bool(_PRODUCT_ROLE.search(ad.job.title)) and not _INSIDE_ROLE.search(ad.job.title)
    )
    for number, (heading, sentence) in enumerate(ad.lines):
        hits = _hits(ad, heading, sentence, number == 0, own)
        for start, end, product in hits:
            rivals = {p.name for *_, p in hits if p.does == product.does}
            how, reason = _how_named(
                heading, sentence, start, end, len(rivals) - 1, number == 0, ours
            )
            theirs = _FOR_THEM if serves else _FOR_PRODUCT if builds else None
            if theirs and not reason and not _says_use(sentence[:start], sentence[end:]):
                how, reason = "named_only" if how == "used_here" else how, theirs
            old = best.get(product.name)
            if old and _RANK[old.how] <= _RANK[how]:
                continue
            clear = product.caution_unless and product.caution_unless.search(
                f"{sentence[:start]} | {sentence[end:]} | {heading} | {ad.job.title}"
            )
            best[product.name] = _Mention(
                product=product,
                ad=ad,
                how=how,
                sentence=_shorten(sentence, start, end),
                heading=heading,
                move=_move(sentence[max(0, start - _LONG_SENTENCE) : start], sentence[end:])
                if how == "used_here"
                else None,
                reason=reason,
                caution=None if clear else product.caution,
            )
    return list(best.values())


# What kind of employer it is

_ABOUT = re.compile(r"(?:About|Life at|Working at) (.{2,40}?)[:?!]?")
_AT = re.compile(r"At ([A-Z][\w.&' -]{1,40}?), (?:we|our|you)\b")


def _employer_names(ads: Sequence[_Ad], account: str) -> set[str]:
    """The published names. A board without any gives the name that half of its ads introduce."""
    names = {ad.job.organization for ad in ads if ad.job.organization}
    if not names:
        said: Counter[str] = Counter()
        for ad in ads:
            matches = (_ABOUT.fullmatch(line) or _AT.match(line) for _, line in ad.lines)
            said.update({match[1] for match in matches if match})
        names = {name for name, count in said.items() if count * 2 >= len(ads)}
    return names | {account.split(".wd")[0]}


_SELLS_IT = "This employer appears to make or sell this product."
_SELLS_THE_KIND = (
    "This employer appears to sell software of this kind, so this may be named as a rival or as "
    "something it connects to."
)
_OWN_PRODUCT = "The employer makes or sells it, so naming it does not show that it is used here."


def _own_words(names: set[str], keys: set[str]) -> frozenset[str]:
    """Everyday product words that open the name of an employer that does not sell the product."""
    sold = {word.casefold() for p in _products() if p.sellers & keys for word in p.names}
    return frozenset(
        word.casefold()
        for product in _products()
        if (product.near or product.ad_near) and not product.sellers & keys
        for word in product.names
        if word.casefold() not in sold  # M3 sells M3, and Infor sells another M3.
        if any(re.match(rf"{re.escape(word)}\b", name, re.I) for name in names)
    )


def _acme_s(names: set[str]) -> re.Pattern[str]:
    """The employer's name before its own systems, as in "Acme's finance tools"."""
    spoken = {name for name in names if name}
    spoken |= {name.split()[0] for name in spoken if len(name.split()[0]) >= 4}
    options = "|".join(re.escape(name) for name in sorted(spoken, key=len, reverse=True))
    return re.compile(
        rf"\b(?:{options})(?:'s|\u2019s|'|\u2019) "
        rf"(?=$|(?:[\w&-]+ ){{0,4}}(?:{_KINDS}|stack|environment|infrastructure|workflows)\b)",
        re.I,
    )


# A sign counts when at least one ad in this many has it. One ad of 2,000 may be a slip.
_SOME_ADS, _MANY_ADS = 100, 20


def _employer_warnings(ads: Sequence[_Ad], names: set[str]) -> list[dict[str, JsonValue]]:
    """Signs that the software named may be someone else's, with the words that show it."""
    lines: dict[str, list[str | None]] = {}
    for ad in ads:
        for line in {line for _, line in ad.lines}:
            lines.setdefault(line, []).append(ad.job.url)
    found: list[dict[str, JsonValue]] = []
    for sort in _employers():
        shown = None
        for pattern, share in ((sort.text, _SOME_ADS), (sort.often, _MANY_ADS)):
            said = [line for line in lines if pattern and pattern.search(line)]
            if said and not shown and sum(len(lines[line]) for line in said) * share >= len(ads):
                shown = (said[0], lines[said[0]][0])
        name = next((each for each in sorted(names) if sort.name.search(each)), None)
        if shown or name:
            found.append(
                {
                    "kind": sort.kind,
                    "warning": sort.says,
                    "sentence": shown[0][:_LONG_SENTENCE] if shown else None,
                    "link": shown[1] if shown else None,
                    "name": None if shown else name,
                }
            )
    return found


# Reading boards


@dataclass(slots=True)
class _Read:
    ads: list[_Ad] = field(default_factory=list)
    total: int | None = None
    urls: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    unsearched: set[str] = field(default_factory=set)
    next_skip: int | None = None
    more: bool = False  # The board has further ads and does not say how many.


_MAPPERS: dict[str, Callable[..., list[Primitive]]] = {
    "greenhouse": mappers_jobs.greenhouse_jobs,
    "lever": mappers_jobs.lever_postings,
    "ashby": mappers_jobs.ashby_jobs,
    "smartrecruiters": mappers_jobs.smartrecruiters_jobs,
    "workable": mappers_jobs.workable_jobs,
    "workday": mappers_jobs.workday_jobs,
    "breezy": mappers_jobs.breezy_jobs,
    "pinpoint": mappers_jobs.pinpoint_jobs,
    "bamboohr": mappers_jobs.bamboohr_jobs,
}


class _LargeBoards:
    """A gateway for boards that send every ad in one answer, which can pass the usual limit."""

    def __init__(self, http: HttpGateway) -> None:
        self._http = http

    async def get(self, url: str, **options: Any) -> HttpResult:
        return await self._http.get(url, max_bytes=_BOARD_BYTES, **options)


class JobToolsAdapter(SourceAdapter):
    provider_id = "job-ad-tools"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        whole = cast(HttpGateway, _LargeBoards(http))
        readers = (
            GreenhouseAdapter(whole),
            LeverAdapter(http),
            AshbyAdapter(whole),
            SmartRecruitersAdapter(http),
            WorkableAdapter(http),
            WorkdayAdapter(http),
            BreezyAdapter(http),
            PinpointAdapter(http),
            BambooHRAdapter(http),
        )
        self._readers: dict[str, SourceAdapter] = {each.provider_id: each for each in readers}
        self._hosted: dict[str, HostedBoard] = {name: kind(http) for name, kind in BOARDS.items()}
        self._http = http
        self._sites = JobSites(http)
        self._refused: dict[str, tuple[float, str]] = {}
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Systems mentioned in job ads",
            description=(
                "Finds the SIEM, EHR, ERP, accounting and property systems that a company mentions "
                "in its own job ads, with the exact sentence, date and link."
            ),
            homepage="https://github.com/MarkLernReBar/pergamon",
            license=_LICENSE,
            attribution="The hiring employer, through its public job board",
            capabilities=(
                CapabilityDescriptor(
                    id="tools.mentioned",
                    summary=(
                        "Which SIEM, EHR, ERP, accounting or property management system does this "
                        "company mention in its own job ads?"
                    ),
                    input_model=ToolsMentioned,
                ),
                CapabilityDescriptor(
                    id="boards.find",
                    summary=(
                        "Which job board or applicant tracking system does this company use, and "
                        "what is its address?"
                    ),
                    input_model=BoardsFind,
                ),
                CapabilityDescriptor(
                    id="employers.search",
                    summary=(
                        "Which companies are hiring for a role, or ask for a product such as "
                        "Splunk in their job ads?"
                    ),
                    input_model=EmployersHiring,
                ),
                CapabilityDescriptor(
                    id="tools.list",
                    summary=(
                        "Which systems, such as SIEM, EHR and ERP products, can be recognised in "
                        "a company's job ads?"
                    ),
                    input_model=ToolsList,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"tools.mentioned", "boards.find", "employers.search", "tools.list"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "tools.list":
            return self._list(cast(ToolsList, options))
        if capability_id == "employers.search":
            return await self._sites.search(cast(EmployersHiring, options))
        if capability_id == "boards.find":
            return await self._boards(cast(BoardsFind, options))
        return await self._mentioned(cast(ToolsMentioned, options))

    # Finding the board

    async def _find(self, company: str) -> tuple[FoundBoards, str]:
        """The boards of a company and one sentence on how sure that is."""
        site = site_name(company)
        if site is None:
            return await self._by_name(company, None)
        self._refused = {
            url: known for url, known in self._refused.items() if monotonic() - known[0] < 3_600
        }
        found = await find_boards(self._http, site, _read_address, self._refused)
        if found.boards or found.others:
            if found.trouble:
                note_unread(barred=found.barred)
            return found, found.note()
        label = site.removeprefix("www.").split(".")[0]
        named, how = await self._by_name(label, site.removeprefix("www."))
        found.boards, found.unsure, found.silent = named.boards, named.unsure, named.silent
        if found.trouble and not found.boards:
            note_unread(barred=found.barred)
        if found.trouble and not (found.pages or found.boards or found.unsure):
            raise found.unknown(
                f"{found.note_on_site()} This says nothing about its job board. If you know the "
                "address of the board, give it as account."
            )
        return found, f"{found.note_on_site()} {how}".strip()

    async def _by_name(self, name: str, site: str | None) -> tuple[FoundBoards, str]:
        """Boards whose account is the company's name.

        Another company can have the same name. With a website, only a board whose ads name that
        website counts. Without one, the board must be the only one of that name.
        """
        plain = _ENDINGS.sub(" ", re.sub(r"[^a-z0-9]+", " ", name.casefold()))
        words = plain.split() or re.findall(r"[a-z0-9]+", name.casefold())
        accounts = list(dict.fromkeys(("".join(words), "-".join(words))))
        if not words or len(accounts[0]) < 2:
            raise InvalidOptions(f"{name} has no name to look for. Give the company's website.")

        silent: list[str] = []
        errors: list[PergamonError] = []

        async def one(board: str, account: str) -> tuple[SiteBoard, bool] | None:
            calls: dict[str, tuple[str, dict[str, Any]]] = {
                "greenhouse": ("jobs.list", {"board_token": account, "include_content": True}),
                "ashby": ("board.get", {"board_name": account}),
                "lever": ("postings.list", {"site": account, "limit": 20}),
            }
            capability, request = calls[board]
            try:
                jobs, _ = await self._jobs(board, capability, **request)
            except InvalidOptions:
                return None  # no account of this board can have such a name
            except PergamonError as exc:
                if not _gone(exc):
                    errors.append(exc)
                    if board.title() not in silent:
                        silent.append(board.title())
                return None
            if not jobs:
                return None
            address = f"https://{_BOARD_HOMES[board]}/{account}"
            same = SiteBoard(board, account, address, address)
            if site is None:
                return same, True
            named = re.compile(rf"(?<![\w-])(?:www\.|\w+\.)?{re.escape(site)}\b", re.I)
            text = json.dumps([job.attributes for job in jobs])
            return same, bool(named.search(text))

        tried = await asyncio.gather(
            *(one(board, account) for account in accounts for board in _BOARD_HOMES)
        )
        found = FoundBoards(site or name, silent=silent)
        found.boards = [each[0] for each in tried if each and each[1]]
        quiet = ""
        if silent:
            note_unread(errors=errors)
            quiet = f" {' and '.join(silent)} did not answer, so a board there is possible."
        if site:
            if found.boards:
                return found, f"A board named {accounts[0]} has ads that name {site}.{quiet}"
            found.unsure = [each[0] for each in tried if each]
            named = " and ".join(f"{b.board} ({b.account})" for b in found.unsure)
            return found, (
                f"A board of that name is on {named}, but its ads do not name {site}. It may "
                "belong to another company. "
                f"Check the company and then give board and account.{quiet}"
                if named
                else quiet.strip()
            )
        if not found.boards and silent:
            raise UpstreamError(
                f"{' and '.join(silent)} did not answer, so it is not known whether {name} has a "
                "board there. Give the company's website or try again later."
            )
        if not found.boards:
            return found, (
                f"No board on Greenhouse, Ashby or Lever is called {accounts[0]}. Most "
                "companies use another system, so give the company's website."
            )
        return found, (
            f"The board was picked by the name {accounts[0]} alone. Another company can have that "
            f"name, so check the company in the ads or give the website.{quiet}"
        )

    async def _boards(self, options: BoardsFind) -> AdapterResult:
        found, how = await self._find(options.company)
        others: list[dict[str, JsonValue]] = [
            {"system": name, "address": link} for name, link in found.others.items()
        ]
        rows = [board_row(board) for board in found.boards]
        return AdapterResult(
            data={
                "company": options.company,
                "boards": cast(JsonValue, rows),
                "count": len(rows),
                "possible_boards": cast(JsonValue, [board_row(board) for board in found.unsure]),
                "other_systems": cast(JsonValue, others),
                "careers_page": found.careers,
                "pages_read": cast(JsonValue, found.pages),
                "note": how,
            },
            source_urls=found.pages or [board.address for board in found.boards],
            primitives=[
                Observation(
                    id=f"{self.provider_id}:board:{board.board}:{board.account}",
                    provider=self.provider_id,
                    title=f"{found.domain} uses {board.board} for its job ads",
                    metric="job_board",
                    value=board.board,
                    url=board.address,
                    attributes=board_row(board),
                )
                for board in found.boards
            ],
        )

    async def _employer(self, options: ToolsMentioned) -> tuple[str, str, FoundBoards | None, str]:
        if options.company is None:
            return *_board_and_account(options), None, ""
        found, how = await self._find(options.company)
        if not found.boards:
            said = f"No job board to read was found for {options.company}. {how}"
            if (found.silent or found.trouble) and not found.others:
                raise found.unknown(said)
            raise ResourceNotFound(said)
        if site_name(options.company) is None and len(found.boards) > 1:
            named = ", ".join(f"{b.board} {b.account}" for b in found.boards)
            raise InvalidOptions(
                f"More than one board is called {options.company}: {named}. They may belong to "
                "different companies. Give the company's website, or board and account."
            )
        first = found.boards[0]
        return first.board, _as_board_writes(first.board, first.account), found, how

    # Calls to the installed readers

    async def _call(self, board: str, capability: str, **options: Any) -> AdapterResult:
        reader = self._readers[board]
        try:
            model = reader.capability(capability).input_model.model_validate(options)
        except ValidationError as exc:
            field_name = exc.errors()[0]["loc"][0]
            raise InvalidOptions(
                f"{options[str(field_name)]} is not a valid {board} {field_name}. Copy the name "
                "from the address of the company's job board."
            ) from exc
        return await reader.execute(capability, model, request_id=self.provider_id)

    async def _jobs(
        self, board: str, capability: str, **options: Any
    ) -> tuple[list[JobPosting], AdapterResult]:
        if board in self._hosted:
            reader = self._hosted[board]
            return await (reader.job if capability == "jobs.get" else reader.jobs)(**options)
        result = await self._call(board, capability, **options)
        rows = _MAPPERS[board](board, capability, result.data, {})
        return cast("list[JobPosting]", rows), result

    async def _read(self, board: str, account: str, options: ToolsMentioned) -> _Read:
        started = monotonic()
        try:
            if board == "workday":
                return await self._read_workday(account, options, started)
            if board in self._hosted:
                return await self._read_hosted(board, account, options, started)
            if board in _ONE_BY_ONE:
                return await self._read_listed(board, account, options, started)
            if board == "lever":
                return await self._read_lever(account)
            capability, name, more = {
                "greenhouse": ("jobs.list", "board_token", {"include_content": True}),
                "ashby": ("board.get", "board_name", {}),
                "workable": ("jobs.list", "account", {}),
                "breezy": ("jobs.list", "company", {}),
                "pinpoint": ("jobs.list", "tenant", {}),
            }[board]
            jobs, result = await self._jobs(board, capability, **{name: account}, **more)
            ads = await asyncio.to_thread(lambda: [_make_ad(board, job) for job in jobs])
            return _Read(ads, len(ads), list(result.source_urls))
        except UpstreamResponseTooLarge as exc:
            raise UpstreamResponseTooLarge(
                f"The {board} board of {account} is over {_BOARD_BYTES // 1_000_000} MB, which is "
                "more than this tool reads."
            ) from exc
        except PergamonError as exc:
            if _gone(exc):
                raise ResourceNotFound(
                    f"{board} has no public job board named {account}. Copy the name from the "
                    "address of the company's job board. The company may use another board."
                ) from exc
            raise

    async def _read_lever(self, account: str) -> _Read:
        """Lever can take many seconds for a page, so later pages are read a few at a time."""
        read = _Read()
        first = 0
        while first < _LEVER_PAGES:
            last = min(first + _LEVER_AT_ONCE, _LEVER_PAGES) if first else 1
            pages = await asyncio.gather(
                *(
                    self._jobs(
                        "lever",
                        "postings.list",
                        site=account,
                        limit=_PAGE_SIZE,
                        skip=page * _PAGE_SIZE,
                    )
                    for page in range(first, last)
                ),
                return_exceptions=True,
            )
            for page in pages:
                if isinstance(page, PergamonError) and read.ads:
                    note_unread(errors=[page])
                    read.notes.append(f"Lever stopped after {len(read.ads)} ads. {page.message}.")
                    return read
                if isinstance(page, BaseException):
                    raise page
                jobs, result = page
                read.ads += [_make_ad("lever", job) for job in jobs]
                read.urls += result.source_urls
                if len(jobs) < _PAGE_SIZE:
                    read.total = len(read.ads)
                    return read
            first = last
        read.notes.append(f"Only the first {len(read.ads)} ads were read. Lever gives no total.")
        return read

    async def _read_listed(
        self, board: str, account: str, options: ToolsMentioned, started: float
    ) -> _Read:
        """SmartRecruiters and BambooHR list titles first, so likely titles are opened first."""
        read = _Read()
        rows: list[JobPosting] = []
        if board == "bamboohr":
            rows, result = await self._jobs(board, "jobs.list", company=account)
            read.urls += result.source_urls
            read.total = result.page.total if result.page else None
        for page in range(_LISTING_PAGES if board == "smartrecruiters" else 0):
            try:
                jobs, result = await self._jobs(
                    board,
                    "postings.list",
                    company=account,
                    limit=_PAGE_SIZE,
                    offset=page * _PAGE_SIZE,
                )
            except PergamonError as exc:
                if not page:
                    raise
                note_unread()
                read.notes.append(f"The list of ads stopped after {len(rows)}. {exc.message}.")
                break
            rows += jobs
            read.urls += result.source_urls
            read.total = result.page.total if result.page else None
            if not result.page or not result.page.next_cursor:
                break
        read.total = max(read.total or 0, len(rows))
        if len(rows) < read.total:
            read.notes.append(f"The board listed {len(rows)} of its {read.total} ads.")
        if board == "smartrecruiters" and not rows:
            read.notes.append(
                "SmartRecruiters gives the same empty answer for a wrong account name, so check it."
            )
        likely = _likely_titles(options)
        rows.sort(key=lambda job: not likely.search(job.title))
        name = "posting_id" if board == "smartrecruiters" else "id"
        capability = "postings.get" if board == "smartrecruiters" else "jobs.get"
        calls = [
            (job, capability, {"company": account, name: str(job.attributes.get("id") or "")})
            for job in rows
        ]
        return await self._open(board, calls, options, read, started)

    async def _read_hosted(
        self, board: str, account: str, options: ToolsMentioned, started: float
    ) -> _Read:
        reader = self._hosted[board]
        read = _Read()
        rows: dict[str, JobPosting] = {}
        found: Counter[str] = Counter()
        for page in range(_LISTING_PAGES):
            try:
                jobs, result = await self._jobs(
                    board, "jobs.list", account=account, offset=page * reader.page_size
                )
            except PergamonError as exc:
                if not rows:
                    raise
                note_unread()
                read.notes.append(f"The list of ads stopped after {len(rows)}. {exc.message}.")
                read.more = read.total is None
                break
            read.urls += result.source_urls
            read.total = (result.page.total if result.page else None) or read.total
            known = len(rows)
            rows |= {str(job.attributes["id"]): job for job in jobs}
            read.more = bool(result.page and result.page.next_cursor)
            if len(jobs) < reader.page_size:
                break
            if len(rows) == known:  # The same page came again.
                read.more = read.total is None
                break
            if not read.more and read.total is not None and len(rows) >= read.total:
                break
            if reader.searches:  # A search finds the ads worth opening on the later pages.
                break
        else:
            if read.total is None:
                read.more = True
                read.notes.append(f"The board has more ads than the {len(rows)} that were listed.")
        read.total = max(read.total or 0, len(rows))
        if reader.searches and (read.more or len(rows) < read.total):
            searched, skipped = _search_words(options)
            tried = await asyncio.gather(
                *(self._jobs(board, "jobs.list", account=account, words=word) for word in searched),
                return_exceptions=True,
            )
            answered = set()
            for word, reply in zip(searched, tried, strict=True):
                if isinstance(reply, PergamonError):
                    note_unread(errors=[reply])
                    read.notes.append(f"{reader.name} did not answer the search for {word}.")
                    continue
                if isinstance(reply, BaseException):
                    raise reply
                answered.add(searched[word])
                for job in reply[0]:
                    number = str(job.attributes["id"])
                    if reader.whole or number not in rows:  # The list had no text of the ad.
                        rows[number] = job
                    found[number] += 1
            read.unsearched = {*skipped.values(), *searched.values()} - answered
            read.notes.append(
                f"Ads were picked by searching {reader.name} for {', '.join(searched)}."
            )
        elif len(rows) < read.total:
            read.notes.append(f"The board listed {len(rows)} of its {read.total} ads.")
        likely = _likely_titles(options)
        order = sorted(rows, key=lambda n: (-found[n], not likely.search(rows[n].title)))
        if reader.whole:  # An ad that came with its text needs no call of its own.
            whole = [n for n in order if rows[n].attributes.get("description")]
            read.ads += await asyncio.to_thread(lambda: [_make_ad(board, rows[n]) for n in whole])
            order = [n for n in order if n not in set(whole)]
        if read.more:
            read.total = None
        calls = [(rows[n], "jobs.get", {"account": account, "number": n}) for n in order]
        return await self._open(board, calls, options, read, started)

    async def _read_workday(self, account: str, options: ToolsMentioned, started: float) -> _Read:
        """Workday searches ad text, so the ads that fit each product name are opened first."""
        named = _WORKDAY.fullmatch(account) or _WORKDAY.fullmatch(account.casefold())
        if named is None:
            raise InvalidOptions(
                "A Workday account looks like tenant.wd5/site. Copy it from the careers address, "
                "such as tenant.wd5.myworkdayjobs.com/site."
            )
        site = account.rsplit("/", 1)[1]
        place = {"tenant": named[1], "wd": int(named[2]), "site": site}
        searched, skipped = _search_words(options)
        words = list(searched)

        async def search(text: str) -> tuple[list[JobPosting], AdapterResult] | PergamonError:
            try:
                return await self._jobs(
                    "workday", "jobs.search", **place, search_text=text, limit=_WORKDAY_PAGE
                )
            except PergamonError as exc:
                return exc

        newest, *searches = await asyncio.gather(*(search(text) for text in ("", *words)))
        if isinstance(newest, PergamonError):
            raise newest
        read = _Read(urls=list(newest[1].source_urls))
        read.total = newest[1].page.total if newest[1].page else None
        failed = [w for w, s in zip(words, searches, strict=True) if isinstance(s, PergamonError)]
        if failed:
            note_unread(errors=[s for s in searches if isinstance(s, PergamonError)])
            read.notes.append(f"Workday did not answer the search for {', '.join(failed)}.")
        if skipped:
            read.notes.append(
                f"Not searched on Workday, which gets at most {_WORKDAY_SEARCHES} searches a call: "
                f"{', '.join(list(skipped)[:_MOST_NAMES])}. Ask for fewer products at a time."
            )
        answered = {searched[word] for word in words if word not in failed}
        read.unsearched = {*skipped.values(), *searched.values()} - answered
        read.notes.append(f"Ads were picked by searching Workday for {', '.join(words)}.")
        found: Counter[str] = Counter()
        jobs: dict[str, JobPosting] = {}
        for group in [*searches, newest]:
            for job in [] if isinstance(group, PergamonError) else group[0]:
                path = str(job.attributes.get("externalPath") or "")
                found[path] += group is not newest
                jobs.setdefault(path, job)
        likely = _likely_titles(options)
        order = sorted(jobs, key=lambda p: (-found[p], not likely.search(jobs[p].title)))
        calls = [(jobs[path], "jobs.get", {**place, "path": path}) for path in order]
        return await self._open("workday", calls, options, read, started)

    async def _open(
        self,
        board: str,
        calls: list[tuple[JobPosting, str, dict[str, Any]]],
        options: ToolsMentioned,
        read: _Read,
        started: float,
    ) -> _Read:
        """Open ads one by one until the asked number or the time is used up."""
        batch = calls[options.skip_ads : options.skip_ads + options.max_ads]
        tasks = [
            asyncio.create_task(self._jobs(board, capability, **request))
            for _, capability, request in batch
        ]
        if tasks:
            left = max(1.0, _SECONDS - (monotonic() - started))
            await asyncio.wait(tasks, timeout=left)
        # A slow ad is passed over once a later one is read, or the next call would stop there too.
        last = max((n for n, task in enumerate(tasks, 1) if task.done()), default=0)
        slow = [n for n, task in enumerate(tasks[:last]) if not task.done()]
        errors: list[PergamonError] = []
        for task, (job, _, request) in zip(tasks, batch, strict=True):
            if not task.done():
                task.cancel()
                continue
            try:
                (opened, *_), _ = task.result()
            except PergamonError as exc:
                errors.append(exc)
                continue
            opened.url = opened.url or job.url
            if board == "bamboohr" and not opened.url:
                opened.url = f"https://{request['company']}.bamboohr.com/careers/{request['id']}"
            opened.organization = opened.organization or _name_of(
                opened.attributes.get("company") or opened.attributes.get("hiringOrganization")
            )
            opened.posted_at = opened.posted_at or job.posted_at
            opened.locations = opened.locations or job.locations
            if department := job.attributes.get("department"):
                opened.attributes.setdefault("department", department)
            read.ads.append(_make_ad(board, opened))
        await asyncio.gather(*tasks, return_exceptions=True)
        done = options.skip_ads + last
        if tasks and not read.ads:
            if not errors:
                raise UpstreamError(
                    f"{board} opened no ad in time. Try again with a lower max_ads."
                )
            if other := next((error for error in errors if not _gone(error)), None):
                raise other
            raise UpstreamError(
                f"The board lists {_ads(read.total or len(calls))} but none of the {len(errors)} "
                "tried could be opened. They may have closed."
                + (f" Set skip_ads to {done} to try the next ones." if done < len(calls) else "")
            )
        if errors:
            # An ad that is gone has closed since. Any other one was not read.
            if unread := [error for error in errors if not _gone(error)]:
                note_unread(errors=unread)
            read.notes.append(f"{_ads(len(errors))} could not be opened. {errors[0].message}.")
        if slow or last < len(tasks):
            note_unread()
        if slow:
            titles = ", ".join(batch[n][0].title for n in slow[:5])
            read.notes.append(
                f"{_ads(len(slow))} did not answer in time and will be passed over: {titles}. Set "
                f"skip_ads to {options.skip_ads + slow[0]} to try again from there."
            )
        if last < len(tasks):
            read.notes.append("Time ran out before every asked ad was opened.")
        if batch and done < len(calls):
            read.next_skip = done
        return read

    # Answers

    async def _mentioned(self, options: ToolsMentioned) -> AdapterResult:
        wanted = _pick_products(options.products)
        board, account, site, how = await self._employer(options)
        read = await self._read(board, account, options)
        names = _employer_names(read.ads, account)
        keys = {_company_key(name) for name in names}
        own = _own_words(names, keys)
        sold = sorted({p.name for p in _products() if p.sellers & keys})
        # "Acme's platform" at a software seller is the product, not a system in use.
        ours = None if sold else _acme_s(names)
        found = await asyncio.to_thread(
            lambda: [m for ad in read.ads for m in _mentions(ad, own, ours, bool(sold))]
        )
        for mention in found:
            if mention.product.name in sold and mention.how != "named_only":
                mention.how, mention.move, mention.reason = "named_only", None, _OWN_PRODUCT
        groups: dict[str, list[_Mention]] = {}
        others: Counter[str] = Counter()
        for mention in found:
            product = mention.product
            asked = (product.name in wanted) if wanted else not options.categories
            if asked or product.category in options.categories:
                groups.setdefault(product.name, []).append(mention)
            else:
                others[product.name] += 1

        company = next((ad.job.organization for ad in read.ads if ad.job.organization), None)
        warnings = await asyncio.to_thread(_employer_warnings, read.ads, names)
        if sold:
            warnings.insert(
                0,
                {
                    "kind": "sells_listed_software",
                    "warning": (
                        "This employer appears to make or sell software on the list. Its ads may "
                        "name its own product, and rivals or products it connects to."
                    ),
                    "products": cast(JsonValue, sold[:20]),
                },
            )
        fields = {p.category for p in _products() if p.name in sold}
        rows = [
            self._row(
                group,
                options.mentions,
                _SELLS_IT
                if name in sold
                else _SELLS_THE_KIND
                if group[0].product.category in fields
                and all(mention.how != "used_here" for mention in group)
                else None,
            )
            for name, group in groups.items()
        ]
        rows.sort(
            key=lambda r: (
                _RANK[str(r["how_named"])],
                -cast(int, r["ads"]),
                str(r["product"]).casefold(),
            )
        )
        with_text = sum(ad.has_text for ad in read.ads)
        unsure: dict[str, dict[str, JsonValue]] = {}
        for ad in read.ads:
            for name, sentence in ad.unsure.items():
                if name not in groups and name not in others and (not wanted or name in wanted):
                    unsure.setdefault(
                        name,
                        {
                            "product": name,
                            "sentence": sentence,
                            "job_title": ad.job.title,
                            "link": ad.job.url,
                        },
                    )
        data: dict[str, JsonValue] = {
            "board": board,
            "account": account,
            "company": company,
            "ads_read": with_text,
            "ads_open": read.total,
            "ads_with_title_only": len(read.ads) - with_text,
            "read_every_ad": with_text == read.total,
            "employer_warnings": cast(JsonValue, warnings),
            "count": len(rows),
            "products": cast(JsonValue, rows),
            "how_named_means": cast(
                JsonValue,
                {k: v for k, v in HOW_NAMED.items() if k in {r["how_named"] for r in rows}},
            ),
        }
        if site:
            data["board_found_on"] = site.boards[0].page
            data["board_address"] = site.boards[0].address
            if len(site.boards) > 1:
                data["other_boards"] = cast(JsonValue, [board_row(b) for b in site.boards[1:]])
        if wanted:
            missing = wanted - groups.keys() - unsure.keys()
            unsearched = set() if with_text == read.total else missing & read.unsearched
            data["not_named"] = cast(JsonValue, sorted(missing - unsearched))
            if unsearched:
                data["not_searched"] = cast(JsonValue, sorted(unsearched))
        if unsure:
            data["unsure_names"] = cast(JsonValue, list(unsure.values())[:_MOST_NAMES])
        if others:
            data["other_products_named"] = cast(JsonValue, [n for n, _ in others.most_common(30)])
        data["note"] = " ".join(
            filter(
                None, [how, *_reading_notes(read, with_text, bool(rows), list(unsure)), *read.notes]
            )
        )
        page = None
        if read.next_skip is not None:
            page = Page(next_cursor=str(read.next_skip), total=read.total)
            data["next_skip_ads"] = read.next_skip
        return AdapterResult(
            data=data,
            source_urls=read.urls,
            page=page,
            primitives=[self._primitive(board, account, company, row) for row in rows],
        )

    @staticmethod
    def _row(group: list[_Mention], shown: int, warning: str | None) -> dict[str, JsonValue]:
        def newest(mention: _Mention) -> float:
            posted = mention.ad.job.posted_at
            return -posted.timestamp() if posted else 0.0

        group = sorted(group, key=lambda m: (_RANK[m.how], m.move is None, newest(m)))
        evidence: dict[tuple[str, str], dict[str, JsonValue]] = {}
        for mention in group:
            job = mention.ad.job
            facts: dict[str, JsonValue] = {
                "how_named": mention.how,
                "sentence": mention.sentence,
                "heading": mention.heading or None,
                "job_title": job.title,
                "department": mention.ad.department,
                "location": "; ".join(job.locations) or None,
                "posted": job.posted_at.date().isoformat() if job.posted_at else None,
                "updated": job.updated_at.date().isoformat() if job.updated_at else None,
                "link": job.url,
            }
            if "@" in mention.sentence:
                facts["contact_in_sentence"] = "may be personal"
            if mention.move:
                facts["move"] = mention.move
            if mention.reason or mention.caution:
                facts["caution"] = " ".join(filter(None, (mention.reason, mention.caution)))
            evidence.setdefault((job.title, mention.sentence), facts)
        first, *more = list(evidence.values())[:shown]
        product = group[0].product
        row: dict[str, JsonValue] = {
            "product": product.name,
            "vendor": product.vendor,
            "category": product.category,
            **first,
            "ads": len(group),
            "ads_by_how_named": dict(Counter(m.how for m in group)),
        }
        if warning:
            row["warning"] = warning
        if more:
            row["more"] = cast(JsonValue, more)
        return row

    def _primitive(
        self, board: str, account: str, company: str | None, row: dict[str, JsonValue]
    ) -> Observation:
        name = str(row["product"])
        how = str(row["how_named"])
        return Observation(
            id=f"{self.provider_id}:{board}:{account}:{_key(name)}",
            provider=self.provider_id,
            title=f"{company or account} job ads name {name} ({how.replace('_', ' ')})",
            summary=str(row["sentence"]),
            metric="software_named_in_job_ads",
            value=name,
            published_at=parse_datetime(row["posted"]),
            url=cast("str | None", row["link"]),
            identifiers={"board": board, "account": account},
            labels=[str(row["category"]), how],
            attributes={k: v for k, v in row.items() if k != "more"},
        )

    def _list(self, options: ToolsList) -> AdapterResult:
        groups = _data()["categories"]
        merged: dict[tuple[str, str], dict[str, JsonValue]] = {}
        for product in _products():
            row = merged.setdefault(
                (product.category, product.name),
                {
                    "product": product.name,
                    "vendor": product.vendor,
                    "category": product.category,
                    "recognised_as": [],
                    "needs_a_nearby_word": [],
                },
            )
            loose = product.near is None and product.ad_near is None
            names = [] if product.words and product.vendor == "Not named" else product.names
            column = "recognised_as" if loose else "needs_a_nearby_word"
            cast("list[JsonValue]", row[column]).extend(names)
        query = _key(options.query or "")
        rows = [
            row
            for row in merged.values()
            if (not options.category or row["category"] == options.category)
            and (
                not query
                or any(
                    query in _key(str(text))
                    for text in (
                        row["product"],
                        row["vendor"],
                        *cast("list[JsonValue]", row["recognised_as"]),
                    )
                )
            )
        ]
        note = "Names under needs_a_nearby_word are everyday words, so they only count next to a "
        note += "word that fits, such as accounting for Sage."
        if not rows:
            note = f"No product on the list fits {options.query or options.category}. {note}"
        shown = rows[: options.limit]
        return AdapterResult(
            data={
                "count": len(shown),
                "total": len(rows),
                "products": cast(JsonValue, shown),
                "categories": {key: str(group["label"]) for key, group in groups.items()},
                "how_named_means": dict(HOW_NAMED),
                "boards_read_whole": [
                    *(b for b in _MAPPERS if b not in (*_ONE_BY_ONE, "breezy")),
                    "teamtailor",
                ],
                "boards_read_ad_by_ad": [b for b in _ONE_BY_ONE if b != "teamtailor"],
                "boards_with_titles_only": ["breezy"],
                "note": note,
            },
            source_urls=[_LIST_URL],
            page=Page(next_cursor=None, total=len(rows)),
            primitives=[
                Observation(
                    id=f"{self.provider_id}:list:{row['category']}:{_key(str(row['product']))}",
                    provider=self.provider_id,
                    title=str(row["product"]),
                    metric="recognised_software",
                    value=str(row["product"]),
                    url=_LIST_URL,
                    labels=[str(row["category"])],
                    attributes=row,
                )
                for row in shown
            ],
        )


def _likely_titles(options: ToolsMentioned) -> re.Pattern[str]:
    """Job titles that tend to name the asked software."""
    groups = _data()["categories"]
    wanted = _pick_products(options.products)
    asked = {p.category for p in _products() if p.name in wanted} | set(options.categories)
    titles = "|".join(groups[key]["titles"] for key in sorted(asked))
    return re.compile(rf"\b(?:{titles or _data()['default_titles']})\b", re.I)


def _search_words(options: ToolsMentioned) -> tuple[dict[str, str], dict[str, str]]:
    """The Workday searches and those left out, each with the product it is for."""
    groups = _data()["categories"]
    wanted = _pick_products(options.products)
    names: dict[str, list[str]] = {}
    for product in _products():
        if product.name in wanted:
            names.setdefault(product.name, []).extend(product.names)
    first: dict[str, str] = {}
    more: list[tuple[int, str, str]] = []
    for product_name, spellings in names.items():
        # A search for Splunk also finds Splunk Enterprise, so only the shorter one is sent.
        short = [
            n
            for n in dict.fromkeys(spellings)
            if not any(f" {o} ".casefold() in f" {n} ".casefold() for o in spellings if o != n)
        ]
        first.setdefault(short[0], product_name)
        more += [(place, word, product_name) for place, word in enumerate(short[1:])]
    for key in options.categories:
        for word in groups[key]["search"]:
            first.setdefault(word, "")
    if not first:
        first = dict.fromkeys(_data()["default_search"], "")
    for _, word, product_name in sorted(more, key=lambda each: each[0]):
        first.setdefault(word, product_name)
    words = list(first.items())
    return dict(words[:_WORKDAY_SEARCHES]), dict(words[_WORKDAY_SEARCHES:])


def _gone(error: PergamonError) -> bool:
    return error.upstream_status == 404 or isinstance(error, ResourceNotFound)


def _ads(number: int) -> str:
    return f"{number} ad{'' if number == 1 else 's'}"


def _reading_notes(read: _Read, with_text: int, found: bool, unsure: list[str]) -> list[str]:
    """Why an answer is empty or partial, in plain words."""
    if not read.ads and read.more:
        return ["No ad was opened. The board has fewer than were passed over, so lower skip_ads."]
    if not read.ads and not read.total:
        return ["The board answered and has no open ads, so there was nothing to read."]
    if not read.ads:
        return [f"No ad was opened. The board has {read.total}, so lower skip_ads."]
    notes = []
    total = "an unknown number of" if read.total is None else str(read.total)
    if with_text == read.total:
        notes.append(f"Every open ad was read, {with_text} in all.")
    else:
        notes.append(f"{with_text} of {total} open ads were read.")
    if titles := len(read.ads) - with_text:
        notes.append(
            f"The board gave no ad text for {_ads(titles)}, so only the title was checked."
        )
    if not with_text:
        notes.append("This cannot show whether the ads name any software.")
    elif not found:
        notes.append(
            f"None of them {'clearly ' if unsure else ''}names a product that was looked for. That "
            "does not prove the company has none."
        )
    if unsure:
        notes.append(
            f"Everyday words that are also product names were seen without a word that shows "
            "which is meant. They are in unsure_names and not counted: "
            f"{', '.join(unsure[:_MOST_NAMES])}."
        )
    if read.next_skip is not None:
        notes.append(f"Set skip_ads to {read.next_skip} to read more.")
    if found:
        notes.append("An ad can be old or copied, so confirm before you rely on it.")
    return notes


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [JobToolsAdapter(settings, http)]
