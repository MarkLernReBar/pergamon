"""The two daily lists of investment advisers that the SEC publishes from Form ADV.

One list holds every adviser that is registered with the SEC or reports to it without registering.
The other holds the advisers of the states. Both give the assets that a registered adviser manages
and how much of it sits in funds. They do not say what kind of fund.

A list unpacks to about 100 MB, so it is read as a stream and only the wanted parts are kept.
"""

from __future__ import annotations

import gzip
import io
import re
import sys
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Literal
from xml.parsers import expat

from pydantic import JsonValue

from pergamon.errors import UpstreamError

Facts = dict[str, JsonValue]
Register = Literal["sec", "state"]
FirmType = Literal["Registered", "ERA"]

SUMMARY = "https://adviserinfo.sec.gov/firm/summary"
# The start of the file name and the outermost element of each list.
FILES: dict[Register, tuple[str, str]] = {
    "sec": ("IA_FIRM_SEC_Feed", "IAPDFirmSECReport"),
    "state": ("IA_FIRM_STATE_Feed", "IAPDFirmStateReport"),
}
LEAST_ADVISERS = 1_000
_MOST_UNPACKED = 400_000_000
_PIECE = 262_144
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
# Each stands once in the entry of a firm.
_KEPT = frozenset(
    ("Info", "MainAddr", "Rgstn", "Filing", "Item3A", "Item5A", "Item5D", "Item5F", "Item7B")
)
# Firms list these pages next to their own site.
_SOCIAL = re.compile(
    r"(?i)//(?!sites\.google\.)(?:[\w-]+\.)*"
    r"(?:(?:linkedin|facebook|twitter|x|instagram|youtube|tiktok|threads|medium|vimeo|glassdoor"
    r"|yelp|spotify|soundcloud|pandora|podbean|google|apple|pinterest|reddit)\.(?:com|net|org)"
    r"|youtu\.be|spoti\.fi|apple\.co|weixin\.qq\.com|goo\.gl)(?=[/?#:]|$)"
)


@dataclass(frozen=True, slots=True)
class Adviser:
    crd: str
    name: str
    legal_name: str
    sec_number: str
    firm_type: FirmType
    with_sec: bool
    sec_status: str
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
        return self.firm_type == "ERA"

    @property
    def url(self) -> str:
        return f"{SUMMARY}/{self.crd}"

    def facts(self) -> Facts:
        clients: list[JsonValue] = [
            {"type": _CLIENTS[letter], "clients": count or None, "assets_usd": money}
            for letter, count, money in sorted(self.clients, key=lambda row: -(row[2] or 0))
        ]
        found: Facts = {
            "crd_number": self.crd,
            "sec_number": self.sec_number or None,
            "firm_name": self.name,
            "legal_name": self.legal_name or None,
            "city": self.city or None,
            "state": self.state or None,
            "country": self.country or None,
            "phone": self.phone or None,
            "registration_status": self.sec_status or None,
            "sec_registered": self.with_sec and not self.exempt,
            "firm_type": self.firm_type,
            "legal_form": self.form or None,
            "aum": self.assets,
            "discretionary_aum": self.discretionary,
            "account_count": self.accounts,
            "employees": self.employees,
            "advises_private_funds": self.private_funds,
            "filing_date": self.filed or None,
            "website": self.website or None,
            "source_url": self.url,
        }
        more: Facts = {
            "street": self.street,
            "zip_code": self.zip_code,
            "status_since": self.since,
            "state_registrations": list(self.regulators),
            "exempt_in_states": list(self.exempt_in),
            "clients": clients,
        }
        return found | {key: value for key, value in more.items() if value not in ("", [])}


@dataclass(frozen=True, slots=True)
class AdviserList:
    register: Register
    advisers: tuple[Adviser, ...]
    generated: str
    url: str
    unread: int


class _Firm:
    """What one entry of the list says, before it is put in order."""

    __slots__ = ("exempt", "held", "regulators", "sites")

    def __init__(self) -> None:
        self.held: dict[str, dict[str, str]] = {}
        self.regulators: list[dict[str, str]] = []
        self.exempt: list[dict[str, str]] = []
        self.sites: list[str] = []


def _text(value: str | None) -> str:
    return " ".join(value.split()) if value else ""


def _same(value: str | None) -> str:
    """A text that many firms share, held once in memory."""
    return sys.intern(_text(value))


def _whole(value: str | None) -> int | None:
    text = (value or "").strip().replace(",", "")
    if not text:
        return None
    if text.isdecimal():
        return int(text)
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        raise UpstreamError("The SEC's adviser list holds a number that could not be read")
    return int(float(text))


def _website(sites: list[str]) -> str:
    """The firm's own site and not its page on a social network."""
    for site in map(_text, sites):
        address = site if "//" in site else f"https://{site}"
        if site and not _SOCIAL.search(address):
            return address
    return ""


def _adviser(firm: _Firm) -> Adviser | None:
    def held(name: str) -> dict[str, str]:
        return firm.held.get(name, {})

    info, place, sec = held("Info"), held("MainAddr"), held("Rgstn")
    crd, legal = _text(info.get("FirmCrdNb")), _text(info.get("LegalNm"))
    name = _text(info.get("BusNm")) or legal
    if not crd.isdecimal() or not name:
        return None
    active = firm.regulators
    exempt = [one for one in firm.exempt if one.get("St") == "ACTIVE"]
    if sec:
        exempt_only, since = sec.get("FirmType") == "ERA", _same(sec.get("Dt"))
    else:
        exempt_only = not active
        since = min((_same(one.get("Dt")) for one in active or exempt), default="")
    money, clients = held("Item5F"), held("Item5D")
    return Adviser(
        crd=crd,
        name=name,
        legal_name=name if legal == name else legal,
        sec_number=_text(info.get("SECNb")),
        firm_type="ERA" if exempt_only else "Registered",
        with_sec=bool(sec),
        sec_status=_same(sec.get("St")),
        since=since,
        regulators=tuple(
            _same(f"{one.get('Cd') or ''} {(one.get('St') or '').lower()}") for one in active
        ),
        exempt_in=tuple(_same(one.get("Cd")) for one in exempt),
        street=_text(f"{place.get('Strt1') or ''} {place.get('Strt2') or ''}"),
        city=_same(place.get("City")),
        state=_same(place.get("State")).upper(),
        country=_same(place.get("Cntry")),
        zip_code=_text(place.get("PostlCd")),
        phone=_text(place.get("PhNb")),
        website=_website(firm.sites),
        form=_same(held("Item3A").get("OrgFormNm")),
        employees=_whole(held("Item5A").get("TtlEmp")),
        assets=_whole(money.get("Q5F2C")),
        discretionary=_whole(money.get("Q5F2A")),
        accounts=_whole(money.get("Q5F2F")),
        clients=tuple(_client_rows(clients)) if clients else (),
        private_funds=held("Item7B").get("Q7B") == "Y",
        filed=_same(held("Filing").get("Dt")),
    )


def _client_rows(clients: dict[str, str]) -> Iterator[tuple[str, int | str, int | None]]:
    for letter in _CLIENTS:
        # A firm with a few clients of a kind may say so in words, such as "Fewer than 5".
        count = _text(clients.get(f"Q5D{letter}2")) or _whole(clients.get(f"Q5D{letter}1")) or 0
        money = _whole(clients.get(f"Q5D{letter}3"))
        if money or count:
            yield letter, count, money


def _pieces(content: bytes) -> Iterator[bytes]:
    opened: Any = io.BytesIO(content)
    if content[:2] == b"\x1f\x8b":
        opened = gzip.GzipFile(fileobj=opened)
    size = 0
    while piece := opened.read(_PIECE):
        size += len(piece)
        if size > _MOST_UNPACKED:
            raise UpstreamError("The SEC's adviser list is larger than this source can read")
        yield piece


def parse_list(content: bytes, register: Register, url: str) -> AdviserList:
    """Read one list firm by firm. An entry without a name or number is counted and left out."""
    parser = expat.ParserCreate()
    parser.buffer_text = True
    generated, saw_root, unread = "", False, 0
    found: list[Adviser] = []
    firm: _Firm | None = None
    regulators: list[dict[str, str]] = []
    letters: list[str] = []

    def no_doctype(*_: object) -> None:
        # Entities, which can name files or grow without end, need a document type first.
        raise UpstreamError("The SEC sent something else than its adviser list")

    def close() -> None:
        nonlocal unread
        if firm is not None:
            row = _adviser(firm)
            if row is None:
                unread += 1
            else:
                found.append(row)

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal firm, generated, saw_root, regulators
        if not saw_root:
            saw_root = True
            if name != FILES[register][1]:
                raise UpstreamError("The SEC sent something else than its adviser list")
            generated = _text(attrs.get("GenOn"))
        elif name == "Firm":
            close()
            firm = _Firm()
            regulators = []
        elif firm is None:
            return
        elif name in _KEPT:
            firm.held.setdefault(name, attrs)
        elif name == "StateRgstn":
            regulators = firm.regulators
        elif name == "ERA":
            regulators = firm.exempt
        elif name == "Rgltr":
            regulators.append(attrs)
        elif name == "WebAddr":
            letters.clear()
            parser.CharacterDataHandler = letters.append
            parser.EndElementHandler = end_site

    def end_site(name: str) -> None:
        if firm is not None:
            firm.sites.append("".join(letters))
        parser.CharacterDataHandler = None
        parser.EndElementHandler = None

    parser.StartDoctypeDeclHandler = no_doctype
    parser.StartElementHandler = start
    try:
        for piece in _pieces(content):
            parser.Parse(piece, False)
        parser.Parse(b"", True)
    except (OSError, EOFError, zlib.error, expat.ExpatError) as exc:
        raise UpstreamError("The SEC's adviser list could not be read") from exc
    close()
    if len(found) < LEAST_ADVISERS or not generated or unread * 100 > len(found):
        raise UpstreamError(
            f"Only {len(found)} advisers could be read in the SEC's list. This is not evidence "
            "that an adviser does not exist"
        )
    return AdviserList(register, tuple(found), generated, url, unread)
