"""Investment advisers by assets, and the private funds each one reports, from Form ADV.

The SEC's adviser site posts two files every day. One holds every adviser that is registered with
the SEC or reports to it. The other holds the advisers of the states. Both give the assets that a
registered adviser manages and how much of it sits in funds. They do not say what kind of fund.

The kind is only in the report of one adviser, a PDF. It shows each answer as the picture of a
round button, so the button that differs from the rest of its question is the answer. The report
draws every page on top of the pages before it, so only what a page shows is read.

This adds two operations to ``iapd``, whose searches by name stay as they are.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import logging
import re
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from time import monotonic
from typing import Any, Literal, NamedTuple, cast
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException
from pydantic import BaseModel, Field, JsonValue, model_validator
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway, ensure_success
from pergamon.manifest import DeclarativeAdapter, ProviderManifest
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, free_memory, read_file

HOST = "reports.adviserinfo.sec.gov"
_LISTS = f"https://{HOST}/reports/CompilationReports"
_INDEX = f"{_LISTS}/CompilationReports.manifest.json"
_SUMMARY = "https://adviserinfo.sec.gov/firm/summary"
_PROVIDER = "iapd"
_MOST_LIST_BYTES = 60_000_000
_MOST_UNPACKED = 400_000_000
_MOST_REPORT_BYTES = 80_000_000
_LEAST_ADVISERS = 1_000
_MOST_REPORTS = 60
_REPORTS_AT_ONCE = 4  # The SEC allows ten requests a second.
_REPORT_SECONDS = 45.0
_KEPT_FILE = "adviser_fund_types.json"
_MOSTLY_FUNDS = 50
_LICENSE = "Public disclosure data of the SEC and the states."
_CREDIT = "U.S. Securities and Exchange Commission, Investment Adviser Public Disclosure"

Facts = dict[str, JsonValue]
Register = Literal["sec", "state"]
FundType = Literal[
    "private_equity", "venture_capital", "hedge", "real_estate", "securitized", "liquidity", "other"
]

_FILES: dict[Register, tuple[str, str]] = {
    "sec": ("IA_FIRM_SEC_Feed", "IAPDFirmSECReport"),
    "state": ("IA_FIRM_STATE_Feed", "IAPDFirmStateReport"),
}
# The seven buttons of question 10 in the order of the form.
_FUND_TYPES: tuple[tuple[str, FundType], ...] = (
    ("hedge fund", "hedge"),
    ("liquidity fund", "liquidity"),
    ("private equity fund", "private_equity"),
    ("real estate fund", "real_estate"),
    ("securitized asset fund", "securitized"),
    ("venture capital fund", "venture_capital"),
    ("Other", "other"),
)
_CLIENTS = {
    "A": "individuals",
    "B": "high_net_worth_individuals",
    "C": "banks",
    "D": "investment_companies",
    "E": "business_development_companies",
    "F": "private_and_other_pooled_funds",
    "G": "pension_plans",
    "H": "charities",
    "I": "state_and_local_governments",
    "J": "other_advisers",
    "K": "insurance_companies",
    "L": "foreign_governments",
    "M": "other_businesses",
    "N": "others",
}
_ASSETS_NOTE = (
    "assets_managed_usd is the regulatory assets under management that the adviser filed. It "
    "counts gross assets and money that investors have promised, so it is above net assets. "
    "filed_on is the day of the filing, and most advisers file once a year."
)
_EXEMPT_NOTE = (
    "Advisers that report without registering, among them most venture capital firms and smaller "
    "private equity firms, file no total. Read their funds with advisers.funds."
)
_TYPE_NOTE = (
    "The lists do not say what kind of fund an adviser runs. Set fund_type to check the report of "
    "each adviser, or read one with advisers.funds."
)


# ------------------------------------------------------------------ the two lists


@dataclass(frozen=True, slots=True)
class Adviser:
    crd: str
    name: str
    legal_name: str
    sec_number: str
    status: str
    since: str
    regulators: tuple[str, ...]
    exempt_in: tuple[str, ...]
    street: str
    city: str
    state: str
    country: str
    zip_code: str
    phone: str
    website: str
    form: str
    employees: int | None
    assets: int | None
    discretionary: int | None
    accounts: int | None
    clients: tuple[tuple[str, int | str, int | None], ...]
    private_funds: bool
    filed: str

    @property
    def fund_assets(self) -> int | None:
        return next((money for letter, _, money in self.clients if letter == "F"), None)

    @property
    def exempt(self) -> bool:
        return self.status == "exempt_reporting"

    def facts(self) -> Facts:
        clients: list[JsonValue] = [
            {"type": _CLIENTS[letter], "clients": count or None, "assets_usd": money}
            for letter, count, money in sorted(self.clients, key=lambda row: -(row[2] or 0))
        ]
        found: Facts = {
            "name": self.name,
            "legal_name": self.legal_name if self.legal_name != self.name else None,
            "crd_number": self.crd,
            "sec_number": self.sec_number,
            "status": self.status,
            "status_since": self.since,
            "states": list(self.regulators),
            "exempt_in_states": list(self.exempt_in),
            "street": self.street,
            "city": self.city,
            "state": self.state,
            "zip_code": self.zip_code,
            "country": self.country,
            "phone": self.phone,
            "website": self.website,
            "company_form": self.form,
            "employees": self.employees,
            "assets_managed_usd": self.assets,
            "discretionary_assets_usd": self.discretionary,
            "accounts": self.accounts,
            "advises_private_funds": self.private_funds,
            "clients": clients,
            "filed_on": self.filed,
            "record_url": f"{_SUMMARY}/{self.crd}",
        }
        return {key: value for key, value in found.items() if value not in (None, "", [])}


@dataclass(frozen=True, slots=True)
class AdviserList:
    advisers: tuple[Adviser, ...]
    generated: str
    url: str


def _whole(text: str | None) -> int | None:
    if not text:
        return None
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        raise UpstreamError("The adviser list holds a number that could not be read")
    return int(float(text))


def _website(firm: Element) -> str:
    """The firm's own site. Firms also list their pages on social media."""
    social = re.compile(
        r"(?i)//(?:[\w-]+\.)*(?:linkedin|facebook|twitter|x|instagram|youtube|youtu|tiktok"
        r"|threads|medium|vimeo|glassdoor|yelp|spotify|google|apple|pinterest|reddit)\.\w+(?:/|$)"
    )
    for node in firm.iterfind("FormInfo/Part1A/Item1/WebAddrs/WebAddr"):
        address = (node.text or "").strip()
        if address and not social.search(address if "//" in address else f"//{address}"):
            return address
    return ""


def _adviser(firm: Element) -> Adviser:
    def held(path: str) -> dict[str, str]:
        node = firm.find(path)
        return {} if node is None else {key: value.strip() for key, value in node.items()}

    info, place, sec = held("Info"), held("MainAddr"), held("Rgstn")
    crd, name = info.get("FirmCrdNb", ""), info.get("BusNm") or info.get("LegalNm", "")
    if not crd.isdigit() or not name:
        raise UpstreamError("The adviser list holds an adviser without a name or number")
    money, clients = held("FormInfo/Part1A/Item5F"), held("FormInfo/Part1A/Item5D")
    active = [node for node in firm.iterfind("StateRgstn/Rgltrs/Rgltr")]
    exempt = [node for node in firm.iterfind("ERA/Rgltrs/Rgltr") if node.get("St") == "ACTIVE"]
    if sec:
        status = "exempt_reporting" if sec.get("FirmType") == "ERA" else "registered"
        since = sec.get("Dt", "")
    else:
        status = "registered" if active else "exempt_reporting"
        since = min((node.get("Dt") or "" for node in active or exempt), default="")
    return Adviser(
        crd=crd,
        name=" ".join(name.split()),
        legal_name=" ".join(info.get("LegalNm", "").split()),
        sec_number=info.get("SECNb", ""),
        status=status,
        since=since,
        regulators=tuple(
            f"{node.get('Cd')} {(node.get('St') or '').lower()}".strip() for node in active
        ),
        exempt_in=tuple(node.get("Cd") or "" for node in exempt),
        street=" ".join(filter(None, (place.get("Strt1"), place.get("Strt2")))),
        city=place.get("City", ""),
        state=place.get("State", ""),
        country=place.get("Cntry", ""),
        zip_code=place.get("PostlCd", ""),
        phone=place.get("PhNb", ""),
        website=_website(firm),
        form=held("FormInfo/Part1A/Item3A").get("OrgFormNm", ""),
        employees=_whole(held("FormInfo/Part1A/Item5A").get("TtlEmp")),
        assets=_whole(money.get("Q5F2C")),
        discretionary=_whole(money.get("Q5F2A")),
        accounts=_whole(money.get("Q5F2F")),
        clients=tuple(
            (letter, count, amount)
            for letter in _CLIENTS
            for count in [clients.get(f"Q5D{letter}2") or _whole(clients.get(f"Q5D{letter}1")) or 0]
            for amount in [_whole(clients.get(f"Q5D{letter}3"))]
            if amount or count
        ),
        private_funds=held("FormInfo/Part1A/Item7B").get("Q7B") == "Y",
        filed=held("Filing").get("Dt", ""),
    )


def parse_list(packed: bytes, root_name: str, url: str) -> AdviserList:
    """Read one list firm by firm. It unpacks to about 80 MB."""
    generated, root = "", None
    found: list[Adviser] = []
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(packed)) as opened:
            for event, node in SafeET.iterparse(
                cast(Any, _Bounded(opened)), events=("start", "end")
            ):
                if root is None:
                    root = node
                    if node.tag != root_name:
                        raise UpstreamError("The SEC sent something else than its adviser list")
                    generated = node.get("GenOn") or ""
                if event == "end" and node.tag == "Firm":
                    found.append(_adviser(node))
                    node.clear()
    except (OSError, EOFError, zlib.error, ParseError, DefusedXmlException) as exc:
        raise UpstreamError("The SEC's adviser list could not be read") from exc
    if len(found) < _LEAST_ADVISERS or not generated:
        raise UpstreamError(f"The SEC's adviser list holds only {len(found)} advisers")
    return AdviserList(tuple(found), generated, url)


class _Bounded:
    """Stops a packed file that unpacks to far more than the real list."""

    def __init__(self, opened: gzip.GzipFile) -> None:
        self._opened, self._read = opened, 0

    def read(self, size: int = -1) -> bytes:
        piece = self._opened.read(size)
        self._read += len(piece)
        if self._read > _MOST_UNPACKED:
            raise UpstreamError("The SEC's adviser list is larger than this source can read")
        return piece


# ------------------------------------------------------------------ the report of one adviser


class PrivateFund(NamedTuple):
    fund_id: str
    name: str
    fund_type: FundType | None
    organized_in: str
    gross_assets: int | None
    least_investment: int | None
    owners: int | None

    def facts(self) -> Facts:
        found: Facts = {
            "name": self.name,
            "fund_id": self.fund_id,
            "fund_type": self.fund_type,
            "organized_in": self.organized_in,
            "gross_assets_usd": self.gross_assets,
            "least_investment_usd": self.least_investment,
            "owners": self.owners,
        }
        return {key: value for key, value in found.items() if value not in (None, "")}


@dataclass(frozen=True, slots=True)
class Report:
    funds: tuple[PrivateFund, ...]
    crd: str

    def by_type(self) -> list[tuple[FundType | None, int, int]]:
        """Each type with its funds and gross assets, the largest first."""
        held: dict[FundType | None, list[int]] = {}
        for fund in self.funds:
            held.setdefault(fund.fund_type, []).append(fund.gross_assets or 0)
        return sorted(
            ((kind, len(money), sum(money)) for kind, money in held.items()),
            key=lambda row: (-row[2], -row[1], str(row[0])),
        )

    def types(self) -> JsonValue:
        return _type_rows(self.by_type())


_PLACED = re.compile(
    rb"(?P<y>-?[\d.]+)\s+Td\b"
    rb"|\((?P<text>(?:\\.|[^\\()])*)\)\s*Tj\b"
    rb"|(?P<name>/[\w.#-]+)\s+Do\b",
    re.DOTALL,
)
# A window on the page, the place of the canvas behind it, and the name of the canvas.
_WINDOW = re.compile(
    rb"[\d.]+ (?P<low>-?[\d.]+) [\d.]+ (?P<height>[\d.]+) re\s+W n\s+"
    rb"[\d.]+ 0\.0+ 0\.0+ (?P<scale>[\d.]+) -?[\d.]+ (?P<shift>-?[\d.]+)\s+cm\s+"
    rb"(?P<name>/[\w.#-]+)\s+Do\b"
)
_ESCAPE = re.compile(rb"\\([0-7]{1,3}|\r\n|.)", re.DOTALL)
_ESCAPES = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"", b"f": b"", b"\n": b"", b"\r\n": b""}
_BUTTON = "\0"
_FUND_ID = re.compile(r"\b805-\d{6,12}\b")


def _unescaped(text: bytes) -> str:
    def one(match: re.Match[bytes]) -> bytes:
        code = match[1]
        if code[:1].isdigit():
            return bytes([int(code, 8) & 255])
        return _ESCAPES.get(code, code)

    return _ESCAPE.sub(one, text).decode("cp1252", errors="replace")


def _pictures(resources: Any, found: dict[str, str]) -> None:
    for name, value in ((resources or {}).get("/XObject") or {}).items():
        item = value.get_object()
        if item.get("/Subtype") == "/Image":
            found[str(name)] = hashlib.sha1(item._data, usedforsecurity=False).hexdigest()[:10]


def _shown(page: Any) -> Iterator[str]:
    """What one page shows, in order. A button is its picture's hash after a zero byte."""
    drawn = page["/Resources"].get("/XObject") or {}
    contents = page.get_contents()
    windows = list(_WINDOW.finditer(contents.get_data())) if contents is not None else []
    if not windows or len(windows) != len(drawn):
        raise UpstreamError("The adviser's report has a layout that could not be read")
    for window in windows:
        form = drawn[window["name"].decode("latin-1")].get_object()
        pictures: dict[str, str] = {}
        _pictures(form.get("/Resources"), pictures)
        scale, shift, low = (float(window[part]) for part in ("scale", "shift", "low"))
        bottom, top = ((edge - shift) / scale for edge in (low, low + float(window["height"])))
        here = 0.0
        for part in _PLACED.finditer(form.get_data()):
            if part["y"] is not None:
                here = float(part["y"])
            elif part["name"] is not None:
                # A page carries only the pictures that it shows.
                if picture := pictures.get(part["name"].decode("latin-1")):
                    yield _BUTTON + picture
            elif bottom <= here < top and (text := " ".join(_unescaped(part["text"]).split())):
                yield text


def _money(tokens: list[str], start: int, stop: int) -> int | None:
    for token in tokens[start:stop]:
        if match := re.fullmatch(r"\$ ?([\d,]+)", token):
            return int(match[1].replace(",", ""))
    return None


def _find(tokens: list[str], text: str, start: int, stop: int) -> int:
    return next((at for at in range(start, stop) if tokens[at].startswith(text)), -1)


def _fund_type(tokens: list[str], start: int, stop: int) -> FundType | None:
    """The one button of the seven that looks different."""
    buttons: list[tuple[str, FundType]] = []
    for at in range(start, min(stop, len(tokens)) - 1):
        label, kind = _FUND_TYPES[len(buttons)]
        if tokens[at].startswith(_BUTTON) and tokens[at + 1] == label:
            buttons.append((tokens[at], kind))
            if len(buttons) == len(_FUND_TYPES):
                break
    looks = Counter(picture for picture, _ in buttons)
    if len(buttons) != len(_FUND_TYPES) or sorted(looks.values()) != [1, len(_FUND_TYPES) - 1]:
        return None
    return next(kind for picture, kind in buttons if looks[picture] == 1)


def _fund(tokens: list[str]) -> PrivateFund:
    """One fund, from the words of its name to the next fund."""
    end = len(tokens)
    given = _find(tokens, "(b)", 0, end)
    number = next((at for at in range(end) if _FUND_ID.search(tokens[at])), -1)
    kind_at = _find(tokens, "What type of fund", 0, end)
    if min(given, number, kind_at) < 0 or number > kind_at:
        raise UpstreamError("The adviser's report lists a fund that could not be read")
    match = _FUND_ID.search(tokens[number])
    assets_at = _find(tokens, "Current gross asset value", kind_at, end)
    least_at = _find(tokens, "Minimum investment commitment", kind_at, end)
    owners_at = _find(tokens, "Approximate number of the", kind_at, end)
    if min(assets_at, least_at, owners_at) < 0:
        raise UpstreamError("The adviser's report lists a fund without its size")
    where = [
        token
        for token in tokens[number + 1 : _find(tokens, "3.", number, kind_at)]
        if not token.startswith(_BUTTON)
        and not re.match(
            r"(?:\d\.|\(|Under the laws|private fund|organized|State|Country|:)", token
        )
    ]
    owners = next(
        (
            token.replace(",", "")
            for token in tokens[owners_at : owners_at + 8]
            if re.fullmatch(r"\d[\d,]*", token)
        ),
        None,
    )
    named = [token for token in tokens[:given] if token.strip(": ")]
    return PrivateFund(
        fund_id=match[0] if match else "",
        name=" ".join(named),
        fund_type=_fund_type(tokens, kind_at, assets_at),
        organized_in=", ".join(where),
        gross_assets=_money(tokens, assets_at, least_at),
        least_investment=_money(tokens, least_at, owners_at),
        owners=int(owners) if owners else None,
    )


def parse_report(content: bytes) -> Report:
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    try:
        reader = PdfReader(io.BytesIO(content))
        tokens = [token for page in reader.pages for token in _shown(page)]
    except (PyPdfError, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise UpstreamError("The adviser's report could not be read") from exc
    text = " ".join(token for token in tokens if not token.startswith(_BUTTON))
    crd = re.search(r"CRD Number: ?(\d+)", text)
    if crd is None:
        raise UpstreamError("The SEC sent something else than the report of an adviser")
    # "Name of the private fund:" is one line or three, as links are drawn on their own.
    starts = []
    for at in range(len(tokens)):
        if not tokens[at].startswith("Name of the"):
            continue
        words, end = tokens[at], at + 1
        while end < len(tokens) and ":" not in words and end < at + 4:
            words, end = f"{words} {tokens[end]}", end + 1
        if words.replace(" :", ":") == "Name of the private fund:":
            starts.append(end)
    funds: dict[str, PrivateFund] = {}
    for start, stop in pairwise([*starts, len(tokens)]):
        # Funds that another adviser reports are listed too, by name and number alone.
        if _find(tokens, "What type of fund", start, stop) < 0:
            continue
        fund = _fund(tokens[start:stop])
        funds.setdefault(fund.fund_id, fund)
    asked = sum(token.startswith("What type of fund") for token in tokens)
    if asked != len(funds):
        raise UpstreamError(
            f"The report describes {asked} funds and only {len(funds)} of them could be read"
        )
    return Report(tuple(funds.values()), crd[1])


# ------------------------------------------------------------------ the operations


class AdviserSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    registry: Register = Field(
        default="sec",
        description=(
            "sec for advisers registered with the SEC, which mostly manage $100 million or more, "
            "and those that report to it. state for smaller advisers that states register."
        ),
    )
    name: str | None = Field(
        default=None, min_length=2, max_length=120, description="Words of the adviser's name."
    )
    state: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z]{2}$",
        description="Two-letter state of the main office, such as TX.",
    )
    city: str | None = Field(
        default=None, min_length=2, max_length=60, description="City of the main office."
    )
    status: Literal["registered", "exempt_reporting"] | None = Field(
        default=None,
        description=(
            "exempt_reporting keeps advisers that report without registering, mostly venture "
            "capital and small private equity firms. They file no total of assets."
        ),
    )
    min_assets: int | None = Field(
        default=None, ge=1, le=10**14, description="Least assets under management in US dollars."
    )
    max_assets: int | None = Field(
        default=None, ge=1, le=10**14, description="Most assets under management in US dollars."
    )
    min_employees: int | None = Field(default=None, ge=1, le=1_000_000)
    max_employees: int | None = Field(default=None, ge=1, le=1_000_000)
    min_fund_share: int | None = Field(
        default=None,
        ge=1,
        le=100,
        description=(
            "Least percent of the assets that sits in private and other pooled funds. Use 90 for "
            "fund managers. Leave it out to include wealth managers. It is 50 when fund_type is "
            "set."
        ),
    )
    fund_type: FundType | None = Field(
        default=None,
        description=(
            "Keep advisers whose largest private funds are of this type, such as private_equity. "
            "This opens the report of each adviser, up to 60 in one call, so also set assets or a "
            "state. Use the next page to go on. With PERGAMON_LAKEHOUSE_DIR set, each report is "
            "read once a year and a whole list then takes one call."
        ),
    )
    sort: Literal["assets", "assets_ascending", "employees", "name"] = "assets"
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=50_000)

    @model_validator(mode="after")
    def _fits(self) -> AdviserSearch:
        for least, most in (
            (self.min_assets, self.max_assets),
            (self.min_employees, self.max_employees),
        ):
            if least and most and least > most:
                raise ValueError("The minimum is above the maximum")
        if self.state and self.state.upper() not in US_STATES.values():
            raise ValueError("Use the two-letter code of a US state")
        if self.status == "exempt_reporting" and (
            self.min_assets or self.max_assets or self.min_fund_share
        ):
            raise ValueError(
                "Advisers that report without registering file no total of assets. Leave out the "
                "asset filters and read their funds with advisers.funds"
            )
        return self


class AdviserFunds(BaseModel, extra="forbid", str_strip_whitespace=True):
    crd_number: str | None = Field(
        default=None, pattern=r"^\d{1,10}$", description="crd_number of advisers.search."
    )
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Name of the adviser, when its number is not known.",
    )
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=5_000)

    @model_validator(mode="after")
    def _one(self) -> AdviserFunds:
        if bool(self.crd_number) == bool(self.name):
            raise ValueError("Give either crd_number or name")
        return self


_ENDINGS = frozenset("LLC LLP LP INC CORP CORPORATION LTD LIMITED CO COMPANY THE PLC".split())


def _words(text: str) -> list[str]:
    """Capitals without dots, so that L.P. and LP are one word."""
    plain = re.sub(r"(?<=\b\w)\.(?=\w\b)", "", text.upper().replace("&", " AND "))
    return re.findall(r"[^\W_]+", plain.replace("'", ""))


def _core(text: str) -> tuple[str, ...]:
    words = _words(text)
    return tuple(word for word in words if word not in _ENDINGS) or tuple(words)


def _named(row: Adviser, asked: tuple[str, ...]) -> bool:
    return set(asked) <= {*_words(row.name), *_words(row.legal_name)}


def _within(value: int | None, least: int | None, most: int | None) -> bool:
    if least is None and most is None:
        return True
    return value is not None and (least or 0) <= value <= (most if most is not None else value)


def _share(row: Adviser) -> float | None:
    """Percent of the assets in funds. Without assets there is no share."""
    return 100 * (row.fund_assets or 0) / row.assets if row.assets else None


class AdviserAdapter(DeclarativeAdapter):
    """``iapd`` with its two searches by name, and two operations on the filings."""

    def __init__(self, manifest: ProviderManifest, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._memory = Memory()
        self._types: _KnownTypes | None = None
        super().__init__(manifest, http)

    def primitive_capabilities(self) -> set[str]:
        return super().primitive_capabilities() | {"advisers.search", "advisers.funds"}

    def describe(self) -> ProviderDescriptor:
        base = super().describe()
        return base.model_copy(
            update={
                "capabilities": (
                    CapabilityDescriptor(
                        id="advisers.search",
                        summary=(
                            "Which investment advisers, wealth managers and private equity or "
                            "hedge fund managers manage a given range of assets in a state? With "
                            "assets under management, employees, clients, phone and website."
                        ),
                        input_model=AdviserSearch,
                    ),
                    CapabilityDescriptor(
                        id="advisers.funds",
                        summary=(
                            "How much does this private equity, venture or hedge fund firm manage, "
                            "and which funds does it run? With the type, gross assets and number "
                            "of owners of each private fund."
                        ),
                        input_model=AdviserFunds,
                    ),
                    *base.capabilities,
                )
            }
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "advisers.search" and isinstance(options, AdviserSearch):
            return await self._advisers(options)
        if capability_id == "advisers.funds" and isinstance(options, AdviserFunds):
            return await self._funds(options)
        return await super().execute(capability_id, options, request_id=request_id)

    # -------------------------------------------------------------- reading

    async def _list(self, register: Register) -> AdviserList:
        async def build() -> AdviserList:
            stem, root = _FILES[register]
            result = await self._http.get(_INDEX, allowed_hosts=(HOST,))
            ensure_success(result, provider=_PROVIDER)
            body = result.json()
            files = body.get("files") if isinstance(body, dict) else None
            names = (
                [str(row.get("name")) for row in files or [] if isinstance(row, dict)]
                if isinstance(files, list)
                else []
            )
            dated: list[tuple[datetime, str]] = []
            for name in names:
                if match := re.fullmatch(rf"{stem}_(\d\d_\d\d_\d{{4}})\.xml\.gz", name):
                    dated.append((datetime.strptime(match[1], "%m_%d_%Y"), name))
            if not dated:
                raise UpstreamError("The SEC's index names no list of advisers")
            url = f"{_LISTS}/{max(dated)[1]}"
            file = await read_file(
                self._http,
                self._settings,
                provider=_PROVIDER,
                url=url,
                allowed_hosts=(HOST,),
                max_bytes=_MOST_LIST_BYTES,
            )
            found = await asyncio.to_thread(parse_list, file.content, root, file.source_url)
            free_memory()
            return found

        return await self._memory.remember(register, build)

    async def _report(self, crd: str) -> tuple[Report, str]:
        async def build() -> tuple[Report, str]:
            file = await read_file(
                self._http,
                self._settings,
                provider=_PROVIDER,
                url=f"https://{HOST}/reports/ADV/{crd}/PDF/{crd}.pdf",
                allowed_hosts=(HOST,),
                max_bytes=_MOST_REPORT_BYTES,
            )
            report = await asyncio.to_thread(parse_report, file.content)
            if report.crd != crd:
                raise UpstreamError("The SEC sent the report of another adviser")
            return report, file.source_url

        return await self._memory.remember(f"report {crd}", build)

    # -------------------------------------------------------------- answers

    async def _advisers(self, options: AdviserSearch) -> AdapterResult:
        listed = await self._list(options.registry)
        asked = _core(options.name) if options.name else ()
        state, city = (options.state or "").upper(), (options.city or "").upper()
        if city and not any(row.city.upper() == city for row in listed.advisers):
            raise InvalidOptions(f"No adviser in this list has its main office in {options.city}")

        least = options.min_fund_share

        def fits(row: Adviser) -> bool:
            share = _share(row)
            return (
                (not asked or _named(row, asked))
                and (not state or row.state.upper() == state)
                and (not city or row.city.upper() == city)
                and (not options.status or row.status == options.status)
                and _within(row.employees, options.min_employees, options.max_employees)
                and (least is None or share is not None and share >= least)
                # An exempt adviser files no total, and advises private funds only.
                and (
                    not options.fund_type
                    or row.private_funds
                    and (share is None or share >= (least or _MOSTLY_FUNDS))
                )
            )

        place = [row for row in listed.advisers if fits(row)]
        found = [
            row for row in place if _within(row.assets, options.min_assets, options.max_assets)
        ]
        order: dict[str, Callable[[Adviser], tuple[Any, ...]]] = {
            "assets": lambda row: (row.assets is None, -(row.assets or 0), row.name, row.crd),
            "assets_ascending": lambda row: (row.assets is None, row.assets or 0, row.name),
            "employees": lambda row: (row.employees is None, -(row.employees or 0), row.name),
            "name": lambda row: (row.name, row.crd),
        }
        found.sort(key=order[options.sort])
        if asked:
            found.sort(key=lambda row: asked not in (_core(row.name), _core(row.legal_name)))
        urls, notes = [_INDEX, listed.url], [_ASSETS_NOTE]
        data: Facts = {"register": options.registry, "list_date": listed.generated}
        if options.fund_type:
            shown, rows, after = await self._of_type(options, found, urls, data)
            notes.append(
                "An adviser counts when funds hold at least half of its assets and its largest "
                "private funds by gross assets are of this type. Feeder and master funds of one "
                "strategy both count, so the funds can add up to more than the adviser manages."
            )
        else:
            shown = found[options.offset : options.offset + options.limit]
            rows = [row.facts() for row in shown]
            after = options.offset + len(shown)
            notes.append(_TYPE_NOTE)
        bounded = options.min_assets or options.max_assets
        without = sum(row.assets is None for row in place) if bounded else 0
        if without or any(row.exempt for row in shown):
            notes.append(_EXEMPT_NOTE)
        if state or city:
            hidden = sum(not row.state for row in listed.advisers if not row.country)
            notes.append(
                f"{hidden:,} advisers of this list work from a home and state no address, so a "
                "search by place leaves them out."
            )
        data |= {
            "advisers": cast(JsonValue, rows),
            "advisers_found": len(found),
            "left_out_without_total": without,
            "notes": cast(JsonValue, notes),
        }
        return AdapterResult(
            data=data,
            source_urls=urls,
            primitives=[_organization(row, facts) for row, facts in zip(shown, rows, strict=True)],
            page=Page(
                total=None if options.fund_type else len(found),
                next_cursor=str(after) if after < len(found) else None,
            ),
            license=_LICENSE,
            attribution=_CREDIT,
        )

    async def _of_type(
        self, options: AdviserSearch, found: list[Adviser], urls: list[str], data: Facts
    ) -> tuple[list[Adviser], list[Facts], int]:
        """Open reports in the order of the list until enough advisers fit."""
        if self._types is None:
            self._types = await asyncio.to_thread(_KnownTypes, self._settings.lakehouse_dir)
        known = self._types
        shown: list[Adviser] = []
        rows: list[Facts] = []
        unread: list[JsonValue] = []
        at, opened = options.offset, 0
        until = monotonic() + _REPORT_SECONDS
        stopped: UpstreamError | None = None
        while at < len(found) and len(shown) < options.limit and stopped is None:
            batch = found[at : at + _REPORTS_AT_ONCE]
            missing = [row for row in batch if known.get(row) is None]
            if missing and (opened >= _MOST_REPORTS or (opened and monotonic() > until)):
                break
            replies = await asyncio.gather(
                *(self._report(row.crd) for row in missing), return_exceptions=True
            )
            opened += len(missing)
            failed: dict[str, UpstreamError] = {}
            for row, reply in zip(missing, replies, strict=True):
                if isinstance(reply, UpstreamError):
                    failed[row.crd] = reply
                elif isinstance(reply, BaseException):
                    raise reply
                else:
                    known.keep(row, reply[0].by_type())
            for row in batch:
                if len(shown) == options.limit:
                    break
                if problem := failed.get(row.crd):
                    # A refusal is meant for every report, so no other one is asked for.
                    if isinstance(problem, UpstreamRateLimited) or problem.upstream_status == 403:
                        stopped = problem
                        break
                    if at == options.offset:
                        raise problem
                    unread.append(
                        {"name": row.name, "crd_number": row.crd, "problem": problem.message}
                    )
                at += 1
                kinds = known.get(row)
                if kinds and kinds[0][0] == options.fund_type:
                    shown.append(row)
                    rows.append({**row.facts(), "private_funds_by_type": _type_rows(kinds)})
                    urls.append(f"https://{HOST}/reports/ADV/{row.crd}/PDF/{row.crd}.pdf")
        await asyncio.to_thread(known.save)
        if stopped and at == options.offset:
            raise stopped
        data |= {
            "reports_opened": opened,
            "advisers_checked": at - options.offset,
            "candidates_not_opened_yet": len(found) - at,
        }
        if stopped:
            data["stopped"] = stopped.message
        if unread:
            data["reports_not_readable"] = unread
        return shown, rows, at

    async def _funds(self, options: AdviserFunds) -> AdapterResult:
        crd = options.crd_number or await self._number(options.name or "")
        report, url = await self._report(crd)
        listed = await self._listed(crd)
        shown = report.funds[options.offset : options.offset + options.limit]
        after = options.offset + len(shown)
        facts = listed.facts() if listed else cast(Facts, {"crd_number": crd})
        total = sum(fund.gross_assets or 0 for fund in report.funds)
        notes = [
            "gross_assets_usd of a fund is before debts. Feeder and master funds of one strategy "
            "both count, so the funds can add up to more than the adviser manages.",
            "least_investment_usd and owners are as the adviser filed them. The report never "
            "names the investors.",
        ]
        if not report.funds:
            notes.append(
                "This report lists no private fund. Funds that another adviser of the same group "
                "reports are not in it."
            )
        if listed and listed.exempt:
            notes.append(
                "This adviser reports without registering, so it files no total of its assets. "
                "The gross assets of its funds are the closest figure."
            )
        else:
            notes.append(_ASSETS_NOTE)
        rows = [fund.facts() for fund in shown]
        return AdapterResult(
            data={
                "adviser": cast(JsonValue, facts),
                "private_funds": len(report.funds),
                "gross_assets_of_all_funds_usd": total,
                "funds_by_type": report.types(),
                "funds": cast(JsonValue, rows),
                "notes": cast(JsonValue, notes),
            },
            source_urls=[url, f"{_SUMMARY}/{crd}"],
            primitives=[
                _organization(listed, facts)
                if listed
                else Organization(
                    id=f"{_PROVIDER}:{crd}", provider=_PROVIDER, title=crd, name=f"Adviser {crd}"
                )
            ],
            page=Page(
                total=len(report.funds),
                next_cursor=str(after) if after < len(report.funds) else None,
            ),
            license=_LICENSE,
            attribution=_CREDIT,
        )

    async def _listed(self, crd: str) -> Adviser | None:
        for register in _FILES:
            for row in (await self._list(register)).advisers:
                if row.crd == crd:
                    return row
        return None

    async def _number(self, name: str) -> str:
        asked = _core(name)
        fitting: list[Adviser] = []
        for register in _FILES:
            fitting = [row for row in (await self._list(register)).advisers if _named(row, asked)]
            same = [row for row in fitting if asked in (_core(row.name), _core(row.legal_name))]
            if len(same) == 1 or len(fitting) == 1:
                return (same or fitting)[0].crd
            if fitting:
                break
        if not fitting:
            raise ResourceNotFound(
                f"No current adviser is named {name!r}. Small fund managers may not have to file."
            )
        some = "; ".join(f"{row.name} ({row.crd})" for row in _largest(fitting)[:6])
        raise InvalidOptions(
            f"{len(fitting)} advisers fit {name!r}. Use the crd_number of one: {some}"
        )


FundTypes = list[tuple[FundType | None, int, int]]


class _KnownTypes:
    """The fund types of each report that was read, kept until the adviser files again.

    A report changes about once a year. The totals of thousands of reports fit in a small file, so
    a list of every private equity firm needs its two hundred reports only once.
    """

    def __init__(self, folder: Path | None) -> None:
        self._path = folder / _KEPT_FILE if folder else None
        self._held: dict[str, FundTypes] = {}
        self._changed = False
        if self._path is None or not self._path.is_file():
            return
        try:
            for key, rows in json.loads(self._path.read_text(encoding="utf-8")).items():
                self._held[str(key)] = [
                    (kind, int(funds), int(money)) for kind, funds, money in rows
                ]
        except (OSError, ValueError, TypeError, AttributeError):
            self._held.clear()  # A damaged file is written again.

    @staticmethod
    def _key(row: Adviser) -> str:
        return f"{row.crd} {row.filed}"

    def get(self, row: Adviser) -> FundTypes | None:
        return self._held.get(self._key(row))

    def keep(self, row: Adviser, kinds: FundTypes) -> None:
        for old in [key for key in self._held if key.startswith(f"{row.crd} ")]:
            del self._held[old]
        self._held[self._key(row)] = kinds
        self._changed = True

    def save(self) -> None:
        if self._path is None or not self._changed:
            return
        partial = self._path.with_suffix(".partial")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            dated = {key: kinds for key, kinds in self._held.items() if not key.endswith(" ")}
            partial.write_text(json.dumps(dated), encoding="utf-8")
            partial.replace(self._path)
            self._changed = False
        except OSError:
            logging.getLogger(__name__).warning("The fund types could not be kept on disk")


def _type_rows(kinds: FundTypes) -> JsonValue:
    return [
        {"fund_type": kind or "not readable", "funds": count, "gross_assets_usd": money}
        for kind, count, money in kinds
    ]


def _largest(rows: Iterable[Adviser]) -> list[Adviser]:
    return sorted(rows, key=lambda row: (-(row.assets or 0), row.name))


def _organization(row: Adviser, facts: Facts) -> Primitive:
    size = f"${row.assets:,} under management, filed {row.filed}." if row.assets else ""
    return Organization(
        id=f"{_PROVIDER}:{row.crd}",
        provider=_PROVIDER,
        title=row.name,
        name=row.name,
        legal_name=row.legal_name or None,
        website=row.website or None,
        industry="Investment advice",
        location=", ".join(filter(None, (row.city, row.state or row.country))) or None,
        url=f"{_SUMMARY}/{row.crd}",
        summary=f"Investment adviser, {row.status.replace('_', ' ')}. {size}".strip(),
        attributes=facts,
    )


def extend(
    adapters: Iterable[SourceAdapter], settings: Settings, http: HttpGateway
) -> Iterator[SourceAdapter]:
    """The manifest providers, with the filings added to ``iapd``."""
    for adapter in adapters:
        if adapter.provider_id == _PROVIDER and isinstance(adapter, DeclarativeAdapter):
            yield AdviserAdapter(adapter.manifest, settings, http)
        else:
            yield adapter
