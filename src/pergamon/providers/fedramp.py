"""FedRAMP Marketplace: cloud products for US federal use and the agencies that authorized them.

FedRAMP publishes its marketplace as JSON files. Listings, status changes, agencies and
authorization letters are exported daily. Impact level, small business status and links between
products exist only in an older file, ``data.json``. Each answer carries the date of both.

The older file also holds some authorization letters the daily export lacks. One is added only when
the product is still listed and the daily export has no letter, active or ended, from that agency
for the product or for the same product under a related ID. An authorization letter is not a
purchase, a contract or a price.

The older file is also the only one that describes the audit firms. The daily listing says which
firm a product names now, so ``assessors.search`` reads both.

Values come back as FedRAMP publishes them. ``products.get`` with ``full_record`` adds the untouched
rows of every file.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import accumulate
from typing import Any, Literal, cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    InvalidOptions,
    ResourceNotFound,
    UpstreamError,
    UpstreamRejected,
)
from pergamon.http import HttpGateway, note_unread
from pergamon.primitives import Organization, Primitive, Product
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import BulkFile, Memory, read_file

_HOSTS = ("raw.githubusercontent.com",)
_REPOSITORY = "FedRAMP/marketplace-fedramp-gov-data"
_LISTINGS = "fedramp-frc-cso-pkg.json"
_STATUSES = "fedramp-status-changelog.json"
_LETTERS = "fedramp-atos.json"
_AGENCIES = "fedramp-agencies.json"
_OLDER = "data.json"
_MAX_FILE_BYTES = 45_000_000
_TTL_SECONDS = 21_600
_SHORT_DESCRIPTION = 300
_EASTERN = ZoneInfo("America/New_York")
# A placeholder, the retired joint board and FedRAMP's own office, which signs no agency letters.
_NOT_AGENCIES = frozenset({"22-000", "22-001", "22-092"})
# Other names people use, or words FedRAMP leaves out of the full name. Either name for Defense
# works, whichever one FedRAMP lists.
_ALSO_KNOWN = {
    "Department of Defense": ("Department of War", "DoW"),
    "Department of War": ("Department of Defense", "DoD", "DoW"),
    "Federal Bureau of Prisons": ("BOP",),
    "Comptroller of the Currency": ("Office",),
    "Fiscal Service": ("Bureau", "BFS"),
    "Federal Reserve System": ("Board of Governors", "FRB"),
    "Corporation for National and Community Service": ("AmeriCorps",),
    "Government National Mortgage Association": ("Ginnie Mae",),
    "Federal Law Enforcement Training Center": ("Centers",),
    "Savannah River National Lab": ("Laboratory",),
    "Science and Technology": ("Directorate",),
}
# An upgraded product gets a new FedRAMP ID, which is the old one plus one of these.
_ID_ENDING = re.compile(r"(?:A|XL|XM)$")
_UEI = re.compile(r"[A-Z0-9]{12}")
# Vendors name their accountable official and lead assessor under many different sections.
_PERSON_KEY = re.compile(
    r"(?:responsible|accountable)\w*official|^(?:contact|leadAssessor|assessors)$", re.IGNORECASE
)
# Vendors do not all follow the published format, so one fact can sit under several names.
_CONTACT_KEYS = {
    "name": ("contactName", "name", "fullName", "pointOfContactName"),
    "title": ("contactTitle", "title", "contactRole", "role"),
    "email": ("contactEmail", "email", "emailAddress"),
    "phone": ("contactPhone", "phone"),
}
_OLDER_FACTS = (
    "status",
    "impact_level",
    "auth_type",
    "ready_date",
    "auth_date",
    "annual_assessment",
    "partnering_agency",
    "authorization",
    "reuse",
    "fedramp_msg",
)
_COMPANY_FILLERS = frozenset(
    {"and", "co", "company", "corp", "corporation", "inc", "llc", "llp", "ltd"}
)
_AGENCY_FILLERS = frozenset({"and", "for", "of", "the", "us"})
_COMMON_AGENCY_WORDS = frozenset(
    {"administration", "agency", "bureau", "command", "defense", "department", "national", "office"}
)

Status = Literal["authorized", "ready", "in_process", "initial_implementation", "delisted"]
_STATUS_WORDS: dict[str, Status] = {
    "fedramp certified": "authorized",
    "fedramp certified (in remediation)": "authorized",
    "fedramp authorized": "authorized",
    "fedramp ready": "ready",
    "agency authorization in process": "in_process",
    "agency in process": "in_process",
    "fedramp in process": "in_process",
    "jab review": "in_process",
    "initial program review": "in_process",
    "final program review": "in_process",
    "initial implementation": "initial_implementation",
    "no status found (delisted)": "delisted",
}
_LEVELS = {
    "high": "High",
    "moderate": "Moderate",
    "low": "Low",
    "li_saas": "LI-SaaS",
    "20x_low": "20x Low",
    "20x_moderate": "20x Moderate",
}
_EXPIRED = (
    "Some letters here are past their expiry date. FedRAMP still lists them, so they are counted."
)
_UNDATED = (
    "expires_on is an agency's last expiry date on file for a product. An agency with an active "
    "letter that has no expiry date counts as not expired."
)
_NOT_A_PURCHASE = (
    "An agency authorization is permission to use a product. It does not prove a purchase, a "
    "contract, a price or current use."
)
_NO_PRODUCT = (
    "FedRAMP's letter file has these letters, but none of its files name the product with this ID. "
    "They are not in any count here. Where a related product is shown, its ID differs only by an "
    "ending such as A, so it is likely the same product."
)
_RELATED_LETTERS = (
    "FedRAMP's letter file has these letters under an ID that none of its files name. That ID "
    "differs from this one only by an ending such as A, so they are likely for this product. They "
    "are not in any count here."
)
_MORE_PRODUCTS = "Some firms have more products than shown. Raise product_limit to see them."
_FIRM_COLUMNS = (
    "id",
    "name",
    "poc",
    "email",
    "address",
    "accredited_since",
    "founded",
    "products_assessing",
    "desc",
    "services",
    "csps",
    "frameworks",
    "logo",
    "clients",
)


class ProductSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Vendor or product words, such as Okta, or the vendor's web address, okta.com.",
    )
    agency: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Federal agency name or its short name, such as Veterans Affairs, VA, DOJ or IRS. "
            "A department also covers its sub-agencies."
        ),
    )
    status: Status | None = Field(
        default=None,
        description=(
            "authorized means cleared for federal use, which FedRAMP now calls Certified. ready "
            "means assessed but not yet authorized. in_process means under review. "
            "initial_implementation means the vendor has only started. delisted products are left "
            "out unless you ask for them."
        ),
    )
    impact_level: (
        Literal["high", "moderate", "low", "li_saas", "20x_low", "20x_moderate"] | None
    ) = Field(
        default=None,
        description=(
            "How sensitive the data may be. high is the strictest. li_saas is for low-risk "
            "software. Newer products may have only a certification_class."
        ),
    )
    certification_class: Literal["A", "B", "C", "D"] | None = Field(
        default=None,
        description="FedRAMP's newer grade. D is the most demanding and A the least.",
    )
    service_model: Literal["SaaS", "PaaS", "IaaS"] | None = Field(
        default=None,
        description="SaaS is finished software, PaaS a platform to build on, IaaS raw computing.",
    )
    assessor: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words from the name of the audit firm, such as Coalfire or Schellman.",
    )
    small_business: bool | None = Field(
        default=None, description="true for vendors listed as a small business, false for others."
    )
    uei: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9]{12}$",
        description="The vendor's 12-character federal Unique Entity ID.",
    )
    limit: int = Field(default=10, ge=1, le=100, description="How many products to return.")
    offset: int = Field(
        default=0, ge=0, le=100_000, description="How many matching products to skip."
    )

    @model_validator(mode="after")
    def _narrowed(self) -> ProductSearch:
        filters = self.model_dump(exclude={"limit", "offset"}, exclude_none=True)
        if not filters:
            raise ValueError("Add at least one filter, such as query, agency or status")
        return self


class AgencySearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Agency name or short name, such as Energy, HHS or FBI. A department also returns its "
            "sub-agencies. Leave out to rank every agency by number of products."
        ),
    )
    limit: int = Field(default=10, ge=1, le=100, description="How many agencies to return.")
    offset: int = Field(
        default=0, ge=0, le=100_000, description="How many matching agencies to skip."
    )


class AssessorSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words from the audit firm's name, such as Coalfire, or its web address, coalfire.com. "
            "Leave out to rank every firm by number of products."
        ),
    )
    product_limit: int = Field(
        default=25, ge=0, le=1000, description="How many products to show for each firm."
    )
    limit: int = Field(default=10, ge=1, le=100, description="How many firms to return.")
    offset: int = Field(default=0, ge=0, le=100_000, description="How many matching firms to skip.")


class ProductGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    fedramp_id: str = Field(
        pattern=r"^[A-Za-z0-9]{6,20}$",
        description="The product's FedRAMP ID from products.search, such as F1512167750.",
    )
    full_record: bool = Field(
        default=False,
        description=(
            "true adds published_rows, every row FedRAMP's files hold for this product, unchanged. "
            "That includes each letter, service descriptions and all documents the vendor lists. "
            "It can be long."
        ),
    )


@dataclass(frozen=True, slots=True)
class _Agency:
    id: str
    name: str
    parent_id: str | None
    parent: str | None
    abbreviation: str | None
    website: str | None
    facts: dict[str, JsonValue]
    words: tuple[str, ...]

    @property
    def label(self) -> str:
        """Many departments have an Office of Inspector General, so an office names its parent."""
        office = self.parent and self.name.startswith("Office of")
        return f"{self.parent}: {self.name}" if office else self.name


@dataclass(frozen=True, slots=True)
class _Letter:
    """Every active letter one agency has for one product, merged."""

    agency_id: str
    first: str | None
    latest: str | None
    expires: str | None
    undated: bool
    as_of: str
    older: bool = False
    odd_date: str | None = None


@dataclass(slots=True)
class _Listing:
    id: str
    facts: dict[str, JsonValue]
    description: str | None
    status: Status | None
    words: tuple[str, ...]
    domain: str | None
    services: tuple[str, ...]
    history: tuple[dict[str, JsonValue], ...] = ()
    letters: tuple[_Letter, ...] = ()
    ended: tuple[str, ...] = ()
    unnamed: int = 0
    unmatched: tuple[str, ...] = ()
    used_by: frozenset[str] | None = None
    uses: frozenset[str] | None = None

    def on_site(self, host: str) -> bool:
        return f".{self.domain}".endswith(f".{host}")


@dataclass(frozen=True, slots=True)
class _Catalog:
    products: dict[str, _Listing]
    agencies: dict[str, _Agency]
    exported: str
    older: str | None
    # Each published table with the column that holds the product ID, as published.
    tables: dict[str, tuple[str, list[dict[str, Any]]]]
    older_agencies: dict[str, dict[str, Any]]
    assessors: dict[str, dict[str, Any]]
    # Why the older file, which is there, could not be read this time.
    older_unread: str = ""

    @property
    def lost(self) -> str:
        return "This call could not read" if self.older_unread else "FedRAMP no longer serves"

    def expired(self, letter: _Letter) -> bool:
        return not letter.undated and (letter.expires or "") < self.exported

    def firm(self, name: object, key: object) -> dict[str, Any] | None:
        """The name goes first because one product has the ID of FedRAMP's placeholder firm."""
        return self.assessors.get(_text(name) or "") or self.assessors.get(str(key))

    def related(self, key: str) -> _Listing | None:
        """A named product whose ID differs only by its ending. The latest listing goes first."""
        return next(
            (
                item
                for item in self.products.values()
                if _family(item.id) == _family(key) and item.id != key and item.facts["product"]
            ),
            None,
        )

    def nameless_letters(self) -> list[dict[str, Any]]:
        """Letters for a product ID that no other file has."""
        return [r for r in self.tables[_LETTERS][1] if r.get("product_id") not in self.products]

    def rows(self, table: str, *keys: str) -> list[dict[str, Any]]:
        column, rows = self.tables.get(table, ("", []))
        return [row for row in rows if _text(row.get(column)) in keys]


def _text(value: object) -> str | None:
    """The published text without the spaces around it, or None when the cell is blank."""
    return (value.strip() or None) if isinstance(value, str) else None


def _day(value: object) -> str | None:
    """The calendar day in US Eastern time. FedRAMP writes its dates as UTC times."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
        return (moment.astimezone(_EASTERN) if moment.tzinfo else moment).date().isoformat()
    except (ValueError, OverflowError):
        return None


def _shown_day(value: object) -> str | None:
    """A date that cannot be read comes back as published."""
    return _day(value) or _text(value)


def _tokens(value: str | None) -> tuple[str, ...]:
    plain = (value or "").casefold().replace("'", "").replace("\u2019", "")
    return tuple(re.findall(r"[^\W_]+", plain))


def _agency_tokens(value: str | None) -> tuple[str, ...]:
    plain = (value or "").casefold().replace("united states", " ")
    plain = re.sub(r"\b([a-z])\.", r"\1", plain)  # u.s. and d.o.j.
    words = ("department" if w == "dept" else w for w in _tokens(plain))
    return tuple(w for w in words if w not in _AGENCY_FILLERS)


def _has_words(wanted: Sequence[str], words: Sequence[str]) -> bool:
    """Match every whole word in any order, or the same name with different spacing."""
    if not wanted:
        return False
    if set(wanted) <= set(words):
        return True
    joined = "".join(wanted)
    if len(joined) < 4:
        return False
    for start in range(len(words)):
        run = ""
        for word in words[start:]:
            run += word
            if run == joined:
                return True
            if len(run) >= len(joined):
                break
    return False


def _asked_agencies(agencies: dict[str, _Agency], query: str) -> list[_Agency]:
    """A department's own name means it and its offices, not every agency that shares a word."""
    wanted = set(_agency_tokens(query)) - {"department"}
    for top in agencies.values():
        names = (
            set(_agency_tokens(name)) - {"department"} for name in (top.name, top.abbreviation)
        )
        if wanted and not top.parent_id and wanted in names:
            return [a for a in agencies.values() if top.id in (a.id, a.parent_id)]
    return [a for a in agencies.values() if _has_words(_agency_tokens(query), a.words)]


def _listed_names(agencies: Sequence[_Agency]) -> str:
    names = sorted((a.label for a in agencies), key=str.casefold)
    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return ", ".join(names[:5]) + more


def _company_words(query: str) -> tuple[str, ...]:
    words = _tokens(query)
    return tuple(w for w in words if w not in _COMPANY_FILLERS) or words


def _host(address: str) -> str | None:
    try:
        host = urlsplit(address if "//" in address else f"//{address}").hostname or ""
    except ValueError:
        return None
    return host.removeprefix("www.") if re.fullmatch(r"[^\s.]+(?:\.[^\s.]+)+", host) else None


def _named_in(host: str, provider: object) -> bool:
    """Whether a vendor's name starts with the main word of a web address, such as zoom.us."""
    label = "".join(_tokens(host.split(".")[-2]))
    return label in accumulate(_tokens(str(provider)))


def _website_host(value: object) -> str | None:
    url = _text(value) or ""
    return _host(url) if url.casefold().startswith(("http://", "https://")) else None


def _dicts(value: object) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _strings(value: object) -> list[str]:
    values = value if isinstance(value, list) else []
    return [text for item in values if (text := _text(item))]


def _need(rows: Iterable[dict[str, Any]], columns: Iterable[str], file: str) -> None:
    """Some vendors leave a column out. A column that no row has was renamed or removed."""
    seen: set[str] = set()
    for row in rows:
        seen.update(row)
    if missing := [column for column in columns if column not in seen]:
        raise UpstreamError(
            f"FedRAMP changed {file}. These columns are missing: {', '.join(missing)}"
        )


def _load(file: BulkFile, name: str) -> dict[str, Any]:
    try:
        payload = json.loads(file.content)
    except ValueError as exc:
        raise UpstreamError(f"FedRAMP returned {name} in a form that is not JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise UpstreamError(f"FedRAMP changed {name}. The data section is missing")
    return payload


def _export(file: BulkFile, name: str, table: str) -> tuple[list[dict[str, Any]], str]:
    payload = _load(file, name)
    rows = _dicts(payload["data"].get(table))
    if not rows:
        raise UpstreamError(f"FedRAMP changed {name}. The {table} table is missing or empty")
    metadata = _dict(payload.get("metadata"))
    promised = metadata.get("total_entries")
    if isinstance(promised, int) and promised != len(rows):
        raise UpstreamError(f"FedRAMP says {name} has {promised} rows, but it has {len(rows)}")
    exported = _day(metadata.get("export_timestamp"))
    if not exported:
        raise UpstreamError(f"FedRAMP changed {name}. The export_timestamp date is missing")
    return rows, exported


def _read_agencies(rows: list[dict[str, Any]]) -> dict[str, _Agency]:
    _need(
        rows,
        ("id", "parent_agency_id", "parent_agency_name", "sub_agency_name", "abbreviation"),
        _AGENCIES,
    )
    tops = [row for row in rows if not _text(row.get("sub_agency_name"))]
    short = {str(row.get("id")): _text(row.get("abbreviation")) for row in tops}
    by_name = {_text(row.get("parent_agency_name")): str(row.get("id")) for row in tops}
    found: dict[str, _Agency] = {}
    for row in rows:
        key, parent = _text(row.get("id")), _text(row.get("parent_agency_name"))
        if not key or not parent or key in _NOT_AGENCIES:
            continue
        sub = _text(row.get("sub_agency_name"))
        # Some offices, such as the National Guard Bureau, carry their own ID as the parent's.
        parent_id = by_name.get(parent) or str(row.get("parent_agency_id"))
        abbreviation = _text(row.get("abbreviation"))
        also = [*_ALSO_KNOWN.get(parent, ()), *_ALSO_KNOWN.get(sub or "", ())]
        words = " ".join(p for p in (parent, sub, short.get(parent_id), abbreviation, *also) if p)
        found[key] = _Agency(
            id=key,
            name=sub or parent,
            parent_id=parent_id if sub else None,
            parent=parent if sub else None,
            abbreviation=abbreviation,
            website=_text(row.get("website")),
            facts={
                "omb_agency_code": _text(row.get("omb_agency_code")),
                "omb_bureau_code": _text(row.get("omb_bureau_code")),
                "cfo_act_agency": row.get("is_cfo_act_agency"),
                "logo_url": _text(row.get("logo")),
            },
            words=_agency_tokens(words),
        )
    return found


def _read_letters(
    rows: list[dict[str, Any]],
    exported: str,
    agencies: dict[str, _Agency],
    listed: set[str],
    upgrades: dict[str, str],
) -> tuple[dict[str, list[_Letter]], dict[str, list[str]], dict[str, int]]:
    _need(rows, ("product_id", "agency_id", "is_active", "ato_date", "exp_date"), _LETTERS)
    active: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    ended: set[tuple[str, str]] = set()
    unnamed: dict[str, int] = defaultdict(int)
    for row in rows:
        product, agency = str(row.get("product_id")), str(row.get("agency_id"))
        if agency not in agencies:
            unnamed[product] += row.get("is_active") is True
        elif row.get("is_active") is True:
            active[product, agency].append(row)
        else:
            ended.add((product, agency))
    joined = sum(len(group) for (product, _), group in active.items() if product in listed)
    if joined * 2 <= sum(row.get("is_active") is not False for row in rows):
        raise UpstreamError(
            f"FedRAMP changed {_LETTERS}. Most active letters no longer match a listed product "
            "and agency"
        )
    for product, agency in list(active):
        upgraded = (upgrades.get(product, product), agency)
        if upgraded not in active and upgraded not in ended:
            active[upgraded] = active[product, agency]
    letters: dict[str, list[_Letter]] = defaultdict(list)
    for (product, agency), group in active.items():
        dated: list[tuple[str, str | None]] = []
        odd: str | None = None
        for row in group:
            day, end = _day(row.get("ato_date")), _day(row.get("exp_date"))
            if day and day > exported:
                odd, day = day, None
            elif not day or not end:
                odd = (not day and _text(row.get("ato_date"))) or odd
                odd = (not end and _text(row.get("exp_date"))) or odd
            dated.append((day or "", end))
        letters[product].append(_merged(agency, dated, exported, odd=odd))
    past: dict[str, list[str]] = defaultdict(list)
    for product, agency in ended:
        if (product, agency) not in active:
            past[product].append(agency)
    return letters, past, unnamed


def _merged(
    agency: str,
    dated: list[tuple[str, str | None]],
    as_of: str,
    *,
    older: bool = False,
    odd: str | None = None,
) -> _Letter:
    """A newer letter can end before an older one, so the last expiry of all counts."""
    days = [day for day, _ in dated if day]
    ends = [end for _, end in dated if end]
    return _Letter(
        agency_id=agency,
        first=min(days, default=None),
        latest=max(days, default=None),
        expires=max(ends, default=None),
        undated=len(ends) < len(dated),
        as_of=as_of,
        older=older,
        odd_date=odd,
    )


def _agency_finder(agencies: dict[str, _Agency]) -> Callable[..., str | None]:
    """Look up today's ID for an agency named in the older file."""
    by_name = {
        (frozenset(_agency_tokens(a.parent)), frozenset(_agency_tokens(a.name))): a.id
        for a in agencies.values()
    }

    def find(key: object, parent: str, sub: str | None) -> str | None:
        above = parent if sub else None
        words = frozenset(_agency_tokens(sub or parent))
        if found := by_name.get((frozenset(_agency_tokens(above)), words)):
            return found
        # FedRAMP gave some old IDs to different agencies, so an ID alone is not enough.
        agency = agencies.get(str(key))
        shared = words & set(_agency_tokens(agency.name)) if agency else set()
        return agency.id if agency and shared - _COMMON_AGENCY_WORDS else None

    return find


def _older_letters(
    firsts: list[dict[str, Any]],
    reuses: list[dict[str, Any]],
    find: Callable[..., str | None],
    as_of: str,
    delisted: set[str],
) -> tuple[dict[str, list[_Letter]], dict[str, set[str]]]:
    """Letters from the older file by product, and the agency names today's list lacks."""
    grouped: dict[tuple[str, str], list[tuple[str, str | None]]] = defaultdict(list)
    unmatched: dict[str, set[str]] = defaultdict(set)
    for row in [*firsts, *reuses]:
        product, parent, sub = (_text(row.get(k)) or "" for k in ("id", "parent", "sub"))
        if not parent or product in delisted or row.get("agency_id") in _NOT_AGENCIES:
            continue
        if agency_id := find(row.get("sub_id") or row.get("agency_id"), parent, sub):
            day = _day(row.get("ato_date")) or ""
            grouped[product, agency_id].append((day, _day(row.get("exp_date"))))
        else:
            unmatched[product].add(sub or parent)
    letters: dict[str, list[_Letter]] = defaultdict(list)
    for (product, agency_id), dated in grouped.items():
        letters[product].append(_merged(agency_id, dated, as_of, older=True))
    return letters, unmatched


def _read_statuses(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    _need(
        rows,
        (
            "product_id",
            "to_status",
            "transition_date",
            "recorded_date",
            "cert_class",
            "cert_type",
            "cert_path",
        ),
        _STATUSES,
    )
    changes: dict[str, list[dict[str, Any]]] = defaultdict(list)
    ordered = sorted(
        rows, key=lambda r: (str(r.get("transition_date")), str(r.get("recorded_date")))
    )
    for row in ordered:
        changes[str(row.get("product_id"))].append(row)
    return changes


def _group(status: str | None) -> Status | None:
    return _STATUS_WORDS.get(status.casefold()) if status else None


def _status_facts(changes: list[dict[str, Any]]) -> dict[str, JsonValue]:
    last = changes[-1] if changes else {}
    authorized: str | None = None
    for change in changes:
        if _group(_text(change.get("to_status"))) == "authorized":
            authorized = authorized or _day(change.get("transition_date"))
        else:
            authorized = None
    return {
        "status": _text(last.get("to_status")),
        "status_since": _shown_day(last.get("transition_date")),
        "authorized_on": authorized,
        "certification_class": _text(last.get("cert_class")),
        "certification_type": _text(last.get("cert_type")),
        "certification_path": _text(last.get("cert_path")),
    }


def _history(key: str, changes: list[dict[str, Any]]) -> tuple[dict[str, JsonValue], ...]:
    return tuple(
        {"fedramp_id": key, "status": status, "date": _shown_day(change.get("transition_date"))}
        for change in changes
        if (status := _text(change.get("to_status")))
    )


def _graded_since(changes: list[dict[str, Any]], older_on: str) -> bool:
    """Whether FedRAMP changed the product's class after the older file's impact level."""
    then = [c for c in changes if (_day(c.get("transition_date")) or "") <= older_on]
    before, now = (_text(c[-1].get("cert_class")) if c else None for c in (then, changes))
    return before != now


def _older_row(row: dict[str, Any]) -> dict[str, Any]:
    """Put a record that only the older file has into the shape of the daily listing."""
    return {
        "ZD_frid_retro": row.get("id"),
        "serviceIdentification": {
            "providerName": row.get("csp"),
            "serviceName": row.get("cso"),
            "serviceDescription": row.get("service_desc"),
            "website": row.get("website"),
            "ueiNumber": row.get("uei"),
            "logo": row.get("logo"),
        },
        "serviceProperties": {
            "serviceType": row.get("service_model"),
            "deploymentModel": row.get("deployment_model"),
            "businessCategory": row.get("business_function"),
        },
        "certifiedServices": [{"serviceName": s} for s in _strings(row.get("all_others"))],
        "assessor": {"name": row.get("independent_assessor")},
    }


def _people(value: object) -> Iterator[tuple[str, object]]:
    """Every person or mailbox a listing names, with what the vendor says it is for."""
    if isinstance(value, list):
        for inner in value:
            yield from _people(inner)
    elif isinstance(value, dict):
        for key, inner in value.items():
            if key == "contactInformation":
                yield from ((str(c.get("contactType") or "Contact"), c) for c in _dicts(inner))
            elif key == "contacts" and isinstance(inner, dict):
                yield from inner.items()
            elif _PERSON_KEY.search(key):
                purpose = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", key).capitalize()
                yield from ((purpose, x) for x in (inner if isinstance(inner, list) else [inner]))
            else:
                yield from _people(inner)


def _contact(purpose: str, published: object) -> dict[str, JsonValue]:
    """One contact under plain names. Anything else the vendor wrote keeps its own name."""
    if not isinstance(published, dict):
        return {"purpose": purpose, "text": cast(JsonValue, published)}
    rest = {k: v for k, v in published.items() if v not in (None, "") and k != "contactType"}
    contact: dict[str, JsonValue] = {"purpose": purpose}
    for name, keys in _CONTACT_KEYS.items():
        if key := next((k for k in keys if k in rest), None):
            contact[name] = rest.pop(key)
    return contact | rest


def _contacts(row: dict[str, Any], older: dict[str, Any]) -> list[dict[str, JsonValue]]:
    found: list[dict[str, JsonValue]] = []
    for part in ({"contactInformation": row.get("contactInformation")}, row):
        for purpose, published in _people(part):
            if published and (contact := _contact(purpose, published)) not in found:
                found.append(contact)
    known = {str(c.get("email")).strip().casefold() for c in found}
    for purpose, column in (("Sales", "sales_email"), ("Security", "security_email")):
        email = _text(older.get(column))
        if email and email.casefold() not in known:
            found.append({"purpose": purpose, "email": email, "source": "older file"})
    return found


def _sales(contacts: list[dict[str, JsonValue]], key: str, *, older: bool) -> JsonValue:
    """The first sales contact's value. An older one counts only for a product no longer listed."""
    return next(
        (
            c[key]
            for c in contacts
            if str(c["purpose"]).casefold() == "sales" and key in c and (older or "source" not in c)
        ),
        None,
    )


def _listing(
    row: dict[str, Any],
    changes: list[dict[str, Any]],
    older: dict[str, Any],
    older_on: str | None,
    *,
    in_latest: bool,
) -> _Listing:
    key = str(row.get("ZD_frid_retro"))
    about, properties = _dict(row.get("serviceIdentification")), _dict(row.get("serviceProperties"))
    provider, name = _text(about.get("providerName")), _text(about.get("serviceName"))
    contacts = _contacts(row, older)
    description = about.get("serviceDescription") or None
    # Some vendors paste a block with their official's name into the description.
    named = any({"name", "lastName", "text"} & contact.keys() for contact in contacts) or (
        "accountable official" in str(description).casefold()
    )
    level, small = _text(older.get("impact_level")), _text(older.get("small_business"))
    outdated = bool(level and older_on and _graded_since(changes, older_on))
    assessor = _text(_dict(row.get("assessor")).get("name"))
    facts: dict[str, JsonValue] = {
        "fedramp_id": key,
        "provider": provider,
        "product": name,
        **_status_facts(changes),
        "impact_level": None if outdated else level,
        **({"impact_level_before_new_class": level} if outdated else {}),
        "service_models": cast(JsonValue, _strings(properties.get("serviceType"))),
        "deployment_model": _text(properties.get("deploymentModel")),
        "business_categories": cast(JsonValue, _strings(properties.get("businessCategory"))),
        "assessor": assessor or _text(older.get("independent_assessor")),
        "small_business": {"Yes": True, "No": False}.get(small or "", small),
        "uei": _text(about.get("ueiNumber")),
        "website": _text(about.get("website")),
        "sales_email": _sales(contacts, "email", older=not in_latest),
        "sales_phone": _sales(contacts, "phone", older=not in_latest),
        "contacts": cast(JsonValue, contacts),
        **({"names_label": "Names in this record may be people."} if named else {}),
        "in_latest_export": in_latest,
        "record_url": f"https://marketplace.fedramp.gov/products/{key}",
    }
    return _Listing(
        id=key,
        facts=facts,
        description=description,
        status=_group(cast("str | None", facts["status"])),
        words=_tokens(f"{provider or ''} {name or ''} {_text(about.get('serviceAcronym')) or ''}"),
        domain=_website_host(about.get("website")),
        services=tuple(
            service
            for item in _dicts(row.get("certifiedServices"))
            if (service := _text(item.get("serviceName")))
        ),
        history=_history(key, changes),
    )


def _read_older(file: BulkFile) -> tuple[dict[str, list[dict[str, Any]]], str]:
    payload = _load(file, _OLDER)
    tables = {name: _dicts(rows) for name, rows in payload["data"].items()}
    _need(
        tables.get("Products", []),
        ("id", "csp", "cso", "impact_level", "small_business", "leveraged_systems"),
        _OLDER,
    )
    letter = ("id", "parent", "sub", "ato_date", "exp_date")
    _need(tables.get("AtoMapping", []), letter, _OLDER)
    _need(tables.get("ReuseMapping", []), (*letter, "sub_id"), _OLDER)
    changed = _day(_dict(payload.get("meta")).get("last_change"))
    if not changed:
        raise UpstreamError(f"FedRAMP changed {_OLDER}. The last_change date is missing")
    return tables, changed


def _check_listings(rows: list[dict[str, Any]]) -> None:
    _need(rows, ("ZD_frid_retro", "serviceIdentification", "serviceProperties"), _LISTINGS)
    _need(rows, ("contactInformation", "assessor", "certifiedServices"), _LISTINGS)
    _need(
        (_dict(row.get("serviceIdentification")) for row in rows),
        ("providerName", "serviceName", "serviceDescription", "website", "ueiNumber"),
        _LISTINGS,
    )
    _need(
        (_dict(row.get("serviceProperties")) for row in rows),
        ("serviceType", "deploymentModel", "businessCategory"),
        _LISTINGS,
    )
    _need(
        (contact for row in rows for contact in _dicts(row.get("contactInformation"))),
        ("contactType", "contactEmail"),
        _LISTINGS,
    )


def _family(key: str) -> str:
    return _ID_ENDING.sub("", key)


def _nameless_facts(row: dict[str, Any]) -> dict[str, JsonValue]:
    return {
        "fedramp_id": row.get("product_id"),
        "active": row.get("is_active"),
        "reuse": row.get("is_reuse"),
        "authorized_on": _shown_day(row.get("ato_date")),
        "expires_on": _shown_day(row.get("exp_date")),
        "logged_on": _shown_day(row.get("log_date")),
        "reason": _text(row.get("log_reason")),
    }


def _add_older(
    letters: dict[str, list[_Letter]], ended: dict[str, list[str]], more: dict[str, list[_Letter]]
) -> None:
    """Add an older letter only when the daily file says nothing about that agency."""
    known = {(_family(key), x.agency_id) for key, group in letters.items() for x in group}
    known |= {(_family(key), agency) for key, group in ended.items() for agency in group}
    for key, group in more.items():
        letters[key] += [x for x in group if (_family(key), x.agency_id) not in known]


def _link(
    products: dict[str, _Listing], older: dict[str, dict[str, Any]], upgrades: dict[str, str]
) -> None:
    """The older file lists, on each product, the other products that run on it."""
    for key in older:
        if item := products.get(upgrades.get(key, key)):
            item.used_by = item.uses = frozenset()
    for key, old in older.items():
        platform = products.get(upgrades.get(key, key))
        for row in _dicts(old.get("leveraged_systems")):
            name = str(row.get("id"))
            user = products.get(upgrades.get(name, name))
            if platform and user and user is not platform:
                platform.used_by = (platform.used_by or frozenset()) | {user.id}
                user.uses = (user.uses or frozenset()) | {platform.id}


def _build(files: dict[str, BulkFile], older_file: BulkFile | None) -> _Catalog:
    rows, listed_on = _export(files[_LISTINGS], _LISTINGS, "frc-cso-pkg")
    _check_listings(rows)
    listed = {str(row.get("ZD_frid_retro")) for row in rows}
    status_rows, statuses_on = _export(files[_STATUSES], _STATUSES, "certprocessstatuschangelog")
    changes = _read_statuses(status_rows)
    upgrades = {
        old: key for key in listed if (old := _family(key)) not in listed and old in changes
    }
    earlier = {key: old for old, key in upgrades.items()}
    agency_rows, agencies_on = _export(files[_AGENCIES], _AGENCIES, "agencies")
    agencies = _read_agencies(agency_rows)
    letter_rows, letters_on = _export(files[_LETTERS], _LETTERS, "atos")
    letters, ended, unnamed = _read_letters(letter_rows, letters_on, agencies, listed, upgrades)
    delisted = {
        key
        for key, group in changes.items()
        if _group(_text(group[-1].get("to_status"))) == "delisted"
    }
    old_tables: dict[str, list[dict[str, Any]]] = {}
    older_on: str | None = None
    unmatched: dict[str, set[str]] = {}
    find = _agency_finder(agencies)
    if older_file:
        old_tables, older_on = _read_older(older_file)
        firsts, reuses = (old_tables.get(name, []) for name in ("AtoMapping", "ReuseMapping"))
        more, unmatched = _older_letters(firsts, reuses, find, older_on, delisted)
        _add_older(letters, ended, more)
    older = {str(row.get("id")): row for row in old_tables.get("Products", [])}

    products: dict[str, _Listing] = {}
    latest = [(row, True) for row in rows if _text(row.get("ZD_frid_retro"))]
    dropped = [(_older_row(row), False) for row in older.values()]
    # The status file has IDs that no file names.
    nameless = [({"ZD_frid_retro": key}, False) for key in changes]
    for row, in_latest in [*latest, *dropped, *nameless]:
        key = str(row.get("ZD_frid_retro"))
        if key in products:
            continue
        item = _listing(
            row, changes.get(key, []), older.get(key, {}), older_on, in_latest=in_latest
        )
        item.letters = tuple(
            sorted(
                letters.get(key, []),
                key=lambda x: (agencies[x.agency_id].label.casefold(), x.agency_id),
            )
        )
        item.unmatched = tuple(sorted(unmatched.get(key, ())))
        item.ended = tuple(sorted(agencies[a].label for a in ended.get(key, [])))
        item.unnamed = unnamed.get(key, 0)
        before = earlier.get(key)
        item.facts |= {"earlier_fedramp_id": before, "replaced_by_fedramp_id": upgrades.get(key)}
        if before:
            item.history = _history(before, changes[before]) + item.history
        products[key] = item
    if not any(item.status == "authorized" for item in products.values()):
        raise UpstreamError("FedRAMP changed its status names. No product reads as authorized")
    _link(products, older, upgrades)
    older_agencies: dict[str, dict[str, Any]] = {}
    for row in old_tables.get("Agencies", []):
        if current := find(row.get("id"), str(row.get("parent")), _text(row.get("sub"))):
            older_agencies[current] = row
    return _Catalog(
        products=products,
        agencies=agencies,
        exported=min(listed_on, agencies_on, letters_on, statuses_on),
        older=older_on,
        tables={
            _LISTINGS: ("ZD_frid_retro", rows),
            _STATUSES: ("product_id", status_rows),
            _LETTERS: ("product_id", letter_rows),
            **{
                f"{_OLDER} {name}": ("id", old_tables.get(name, []))
                for name in ("Products", "AtoMapping", "ReuseMapping")
            },
        },
        older_agencies=older_agencies,
        assessors={
            key: row
            for row in old_tables.get("Assessors", [])
            for key in (_text(row.get("name")), str(row.get("id")))
            if key
        },
    )


class FedrampMarketplaceAdapter(SourceAdapter):
    provider_id = "fedramp-marketplace"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory(_TTL_SECONDS)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"products.search", "products.get", "agencies.search", "assessors.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="FedRAMP Marketplace",
            description=(
                "Find cloud software cleared for US federal use, the agencies that authorized it "
                "and the vendor's sales and security contacts."
            ),
            homepage="https://marketplace.fedramp.gov/",
            license=(
                "U.S. Government public data. The repository states no license. Product "
                "descriptions are written by the vendors"
            ),
            attribution="FedRAMP Marketplace, U.S. General Services Administration (GSA)",
            capabilities=(
                CapabilityDescriptor(
                    id="products.search",
                    summary=(
                        "Find which federal agencies have authorized a cloud software vendor such "
                        "as Okta, or which FedRAMP products an agency such as the VA has "
                        "authorized, with impact level and government sales email."
                    ),
                    input_model=ProductSearch,
                ),
                CapabilityDescriptor(
                    id="agencies.search",
                    summary=(
                        "List federal agencies by how many FedRAMP cloud products each has "
                        "authorized, with the product and vendor names."
                    ),
                    input_model=AgencySearch,
                ),
                CapabilityDescriptor(
                    id="assessors.search",
                    summary=(
                        "Find FedRAMP audit firms (3PAO assessors) by name, with a contact name, "
                        "email, address, consulting services and the products that name each firm."
                    ),
                    input_model=AssessorSearch,
                ),
                CapabilityDescriptor(
                    id="products.get",
                    summary=(
                        "Get one FedRAMP product by ID with every agency that authorized it, "
                        "dates, status history, every contact and the products it runs on."
                    ),
                    input_model=ProductGet,
                ),
            ),
        )

    def _url(self, name: str) -> str:
        return f"https://{_HOSTS[0]}/{_REPOSITORY}/main/{name}"

    async def _file(self, name: str) -> BulkFile:
        return await read_file(
            self._http,
            self._settings,
            provider=self.provider_id,
            url=self._url(name),
            allowed_hosts=_HOSTS,
            max_bytes=_MAX_FILE_BYTES,
        )

    async def _older_file(self) -> tuple[BulkFile | None, str]:
        """The older file, or why it is there and could not be read."""
        try:
            file = await self._file(_OLDER)
            await asyncio.to_thread(_read_older, file)
        except UpstreamError as exc:
            if isinstance(exc, UpstreamRejected) and exc.upstream_status in (404, 410):
                return None, ""
            note_unread()
            return None, exc.message
        return file, ""

    async def _fetch(self) -> _Catalog:
        names = (_LISTINGS, _STATUSES, _LETTERS, _AGENCIES)
        (older, unread), daily = await asyncio.gather(
            self._older_file(), asyncio.gather(*(self._file(name) for name in names))
        )
        catalog = await asyncio.to_thread(_build, dict(zip(names, daily, strict=True)), older)
        return replace(catalog, older_unread=unread)

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        catalog = await self._memory.remember("catalog", self._fetch)
        if capability_id == "products.search" and isinstance(options, ProductSearch):
            return self._search_products(catalog, options)
        if capability_id == "agencies.search" and isinstance(options, AgencySearch):
            return self._search_agencies(catalog, options)
        if capability_id == "assessors.search" and isinstance(options, AssessorSearch):
            return self._search_assessors(catalog, options)
        if capability_id == "products.get" and isinstance(options, ProductGet):
            return self._get_product(catalog, options)
        raise InvalidOptions(
            "Expected products.search, agencies.search, assessors.search or products.get"
        )

    def _result(
        self,
        catalog: _Catalog,
        data: dict[str, JsonValue],
        items: list[Primitive],
        notes: list[str],
        page: Page | None = None,
    ) -> AdapterResult:
        dated = (
            f"FedRAMP exported these records on {catalog.exported}. They may have changed since."
        )
        names = [_LISTINGS, _STATUSES, _LETTERS, _AGENCIES, *([_OLDER] if catalog.older else [])]
        if catalog.older_unread:
            notes = [
                *notes,
                "Agency letters that are only in FedRAMP's older file are missing. The error was: "
                f"{catalog.older_unread.rstrip('.')}.",
            ]
        return AdapterResult(
            data={
                **data,
                "exported_on": catalog.exported,
                "older_file_dated": catalog.older,
                "note": " ".join(
                    [
                        *notes,
                        dated,
                        _NOT_A_PURCHASE,
                        "A null means FedRAMP's files leave that field blank or have no record "
                        "for it.",
                    ]
                ),
            },
            primitives=items,
            source_urls=[self.descriptor.homepage, *(self._url(name) for name in names)],
            page=page,
            cache_ttl_seconds=_TTL_SECONDS,
        )

    @staticmethod
    def _product_notes(
        catalog: _Catalog, items: Sequence[_Listing], letters: Iterable[_Letter]
    ) -> list[str]:
        if not items:
            return []
        letters = list(letters)
        notes = []
        if catalog.older:
            notes.append(
                "Impact level, small business status, product links and a few assessor names come "
                f"from an older FedRAMP file dated {catalog.older} and may be out of date."
            )
            if any(letter.older for letter in letters):
                notes.append("Some agency letters are only in that older file.")
        else:
            notes.append(
                f"{catalog.lost} the file with impact level, small business status and "
                "links between products, so those are null."
            )
        if any("impact_level_before_new_class" in item.facts for item in items):
            notes.append(
                "impact_level is null when FedRAMP changed the product's class after that file. "
                "impact_level_before_new_class has the older value."
            )
        if any(not (x.facts["status"] or x.facts["in_latest_export"]) for x in items):
            notes.append("A product with no status is only in that file and may have left since.")
        if any(item.facts["product"] is None for item in items):
            notes.append("FedRAMP's files give some IDs a status but no product name.")
        if any(item.facts["earlier_fedramp_id"] for item in items):
            notes.append(
                "earlier_fedramp_id is the ID a product had before FedRAMP gave it a new one. "
                "authorized_on covers only the new ID."
            )
        if any(item.facts["replaced_by_fedramp_id"] for item in items):
            notes.append("Look up replaced_by_fedramp_id for the product's current record.")
        if any(catalog.expired(letter) for letter in letters):
            notes.append(_EXPIRED)
        if any(letter.undated for letter in letters):
            notes.append(_UNDATED)
        return notes

    def _letter(self, catalog: _Catalog, letter: _Letter) -> dict[str, JsonValue]:
        agency = catalog.agencies[letter.agency_id]
        facts: dict[str, JsonValue] = {
            "agency": agency.name,
            "parent_agency": agency.parent,
            "abbreviation": agency.abbreviation,
            "first_authorized_on": letter.first,
            "latest_authorized_on": letter.latest,
            "expires_on": letter.expires,
            "expired": catalog.expired(letter),
            "as_of": letter.as_of,
        }
        if letter.odd_date:
            facts["date_warning"] = f"The file also shows {letter.odd_date}, which is not usable"
        return facts

    def _facts(self, catalog: _Catalog, item: _Listing) -> dict[str, JsonValue]:
        return {
            **item.facts,
            "agency_count": len(item.letters),
            "expired_agency_count": sum(catalog.expired(x) for x in item.letters),
            "agencies": [catalog.agencies[x.agency_id].label for x in item.letters],
            "agencies_only_in_older_file": [
                catalog.agencies[x.agency_id].label for x in item.letters if x.older
            ],
        }

    def _product(self, item: _Listing, facts: dict[str, JsonValue]) -> Product:
        uei = str(item.facts["uei"]).upper()
        identifiers = {
            "fedramp_id": item.id,
            "uei": uei if _UEI.fullmatch(uei) else None,
            "domain": item.domain,
        }
        name = str(item.facts["product"] or f"FedRAMP ID {item.id}")
        return Product(
            id=f"{self.provider_id}:{item.id}",
            provider=self.provider_id,
            title=name[:300],
            name=name[:300],
            brand=cast("str | None", item.facts["provider"]),
            description=item.description,
            url=str(item.facts["record_url"]),
            identifiers={key: value for key, value in identifiers.items() if value},
            attributes={
                k: v for k, v in facts.items() if k not in ("description", "published_rows")
            },
        )

    def _search_products(self, catalog: _Catalog, options: ProductSearch) -> AdapterResult:
        if catalog.older is None and (options.impact_level or options.small_business is not None):
            raise UpstreamError(
                f"{catalog.lost} the file with impact level and small business status. "
                "Search without those filters, or use certification_class"
            )
        notes: list[str] = []
        wanted: set[str] | None = None
        if options.agency:
            asked = _asked_agencies(catalog.agencies, options.agency)
            wanted = {agency.id for agency in asked}
        found = self._matching(catalog, options, wanted, notes)
        host = _host(options.query or "")
        if options.agency and not wanted:
            notes.append(
                f"No agency in FedRAMP's list matches {options.agency}. Try a shorter name "
                "or the abbreviation."
            )
        elif options.agency:
            whole = any(all(top.id in (a.id, a.parent_id) for a in asked) for top in asked)
            if not found or not whole:
                notes.append(f"{options.agency} matched {_listed_names(asked)}.")
            if not found:
                notes.append(
                    "FedRAMP has no active letter from there that fits. That does not prove the "
                    "agency uses no cloud software."
                )
        elif not found and not notes:
            retry = "Search by the vendor's name." if host else "Try fewer words."
            notes.append(f"No product in the FedRAMP Marketplace files fits. {retry}")
        shown = found[options.offset : options.offset + options.limit]
        if host and not all(item.on_site(host) for item in shown):
            notes.append(
                "FedRAMP does not list that web address for all products here. Some match it only "
                "by name, so check the vendor."
            )
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        for item in shown:
            facts = self._facts(catalog, item)
            text = item.description
            if cut := bool(text and len(text) > _SHORT_DESCRIPTION):
                text = str(text)[:_SHORT_DESCRIPTION].rsplit(" ", 1)[0] + "..."
            facts |= {"description": text, "description_cut": cut}
            if wanted:
                facts["matching_authorizations"] = [
                    self._letter(catalog, x) for x in item.letters if x.agency_id in wanted
                ]
            rows.append(facts)
            items.append(self._product(item, facts))
        if any(cast("dict[str, JsonValue]", row)["description_cut"] for row in rows):
            notes.append("Long descriptions are cut here. products.get has the full text.")
        notes += self._product_notes(catalog, shown, (x for item in shown for x in item.letters))
        return self._paged(catalog, "products", rows, items, notes, len(found), options)

    def _matching(
        self,
        catalog: _Catalog,
        options: ProductSearch,
        wanted: set[str] | None,
        notes: list[str],
    ) -> list[_Listing]:
        """The products that fit, most agencies first. Adds a note on what was left out."""
        found: list[_Listing] = []
        delisted = 0
        blank: Counter[str] = Counter()
        for item in catalog.products.values():
            if not self._fits(item, options, wanted):
                continue
            missing = self._missing(item, options)
            if options.status is None and item.status == "delisted":
                delisted += not missing
            elif missing:
                blank[missing] += 1
            else:
                found.append(item)
        if delisted:
            notes.append(
                f"Delisted products that also fit: {delisted}. Set status to delisted to see them."
            )
        unread = {
            str(i.facts["status"] or "blank") for i in catalog.products.values() if i.status is None
        }
        if options.status and unread:
            notes.append(
                "The status filter skips products whose status this tool does not know: "
                f"{', '.join(sorted(unread))}."
            )
        for name, number in blank.items():
            notes.append(f"{number} more otherwise fit but have no known {name}.")
        if blank["impact level"]:
            notes.append("Try certification_class for those with no impact level.")
        return sorted(
            found,
            key=lambda i: (
                -len(i.letters),
                str(i.facts["provider"]).casefold(),
                str(i.facts["product"]).casefold(),
                i.id,
            ),
        )

    @staticmethod
    def _missing(item: _Listing, options: ProductSearch) -> str | None:
        """The first filtered fact that FedRAMP leaves blank for this product."""
        filters = (
            ("impact level", options.impact_level, item.facts["impact_level"]),
            ("small business status", options.small_business, item.facts["small_business"]),
            ("assessor", options.assessor, item.facts["assessor"]),
        )
        return next((n for n, asked, fact in filters if asked is not None and fact is None), None)

    @staticmethod
    def _fits(item: _Listing, options: ProductSearch, wanted: set[str] | None) -> bool:
        """Whether every filter fits. A blank fact counts as fitting, see _missing."""
        facts = item.facts
        if options.query:
            host = _host(options.query)
            site = host and (item.on_site(host) or _named_in(host, facts["provider"] or ""))
            if not site and not _has_words(_company_words(options.query), item.words):
                return False
        if wanted is not None and not any(x.agency_id in wanted for x in item.letters):
            return False
        if options.status and item.status != options.status:
            return False
        if options.certification_class:
            grade = str(facts["certification_class"] or "")
            if not grade.startswith(f"Class {options.certification_class}"):
                return False
        models = facts["service_models"]
        if options.service_model and options.service_model not in cast("list[str]", models):
            return False
        level, small, assessor = (facts["impact_level"], facts["small_business"], facts["assessor"])
        if options.impact_level and level not in (None, _LEVELS[options.impact_level]):
            return False
        if options.small_business is not None and small not in (None, options.small_business):
            return False
        if options.assessor and assessor:
            if not _has_words(_company_words(options.assessor), _tokens(str(assessor))):
                return False
        return not options.uei or str(facts["uei"]).upper() == options.uei.upper()

    def _paged(
        self,
        catalog: _Catalog,
        key: str,
        rows: list[JsonValue],
        items: list[Primitive],
        notes: list[str],
        total: int,
        options: ProductSearch | AgencySearch | AssessorSearch,
    ) -> AdapterResult:
        end = options.offset + len(rows)
        return self._result(
            catalog,
            {key: rows, "count": len(rows), "total": total},
            items,
            notes,
            Page(total=total, next_cursor=str(end) if rows and end < total else None),
        )

    def _search_agencies(self, catalog: _Catalog, options: AgencySearch) -> AdapterResult:
        signed: dict[str, list[tuple[_Listing, _Letter]]] = defaultdict(list)
        family: dict[str, set[str]] = defaultdict(set)
        for item in catalog.products.values():
            if item.status == "delisted":
                continue
            for letter in item.letters:
                agency = catalog.agencies[letter.agency_id]
                signed[agency.id].append((item, letter))
                family[agency.parent_id or agency.id].add(item.id)
        found = list(catalog.agencies.values())
        notes: list[str] = []
        if options.query:
            words = _agency_tokens(options.query)
            found = [a for a in found if _has_words(words, a.words)]
            if not found:
                notes.append(
                    f"No agency in FedRAMP's list matches {options.query}. Try a shorter name or "
                    "the abbreviation."
                )

        def reach(agency: _Agency) -> int:
            return len(signed[agency.id] if agency.parent_id else family[agency.id])

        found.sort(key=lambda a: (-reach(a), a.parent_id is not None, a.name.casefold(), a.id))
        shown = found[options.offset : options.offset + options.limit]
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        for agency in shown:
            facts = self._agency_facts(catalog, agency, signed[agency.id], reach(agency))
            rows.append(facts)
            items.append(
                Organization(
                    id=f"{self.provider_id}:agency:{agency.id}",
                    provider=self.provider_id,
                    title=agency.label,
                    name=agency.name,
                    jurisdiction="United States",
                    website=agency.website,
                    url=str(facts["record_url"]),
                    identifiers={"fedramp_agency_id": agency.id},
                    attributes=facts,
                )
            )
        if rows:
            notes.append(
                "product_count and products cover letters signed under that exact agency name. "
                "product_count_with_sub_agencies counts each product once across the department. "
                "Do not add rows together. Delisted products are left out. Zero means FedRAMP has "
                "no active letter on file. FedRAMP's placeholder agency and its retired joint "
                "board are not agencies and have no row."
            )
        letters = [letter for agency in shown for _, letter in signed[agency.id]]
        if any(letter.older for letter in letters):
            notes.append(
                "products_only_in_older_file names products whose letter appears only in an older "
                f"FedRAMP file dated {catalog.older}. They are counted but may be out of date."
            )
        if any(agency.id in catalog.older_agencies for agency in shown):
            notes.append(
                "products_in_review and fedramp_contact_email come from the older file dated "
                f"{catalog.older}."
            )
        if any(catalog.expired(letter) for letter in letters):
            notes.append(_EXPIRED)
        return self._paged(catalog, "agencies", rows, items, notes, len(found), options)

    @staticmethod
    def _agency_facts(
        catalog: _Catalog, agency: _Agency, signed: list[tuple[_Listing, _Letter]], reach: int
    ) -> dict[str, JsonValue]:
        def names(letters: Iterable[tuple[_Listing, _Letter]]) -> list[JsonValue]:
            listed = (
                f"{item.facts['provider']}: {item.facts['product']}"
                if item.facts["product"]
                else f"FedRAMP ID {item.id}"
                for item, _ in letters
            )
            return [*sorted(listed, key=str.casefold)]

        nameless = []
        for row in catalog.nameless_letters():
            if row.get("agency_id") == agency.id:
                letter = _nameless_facts(row)
                if item := catalog.related(str(row.get("product_id"))):
                    letter["related_product"] = {
                        k: item.facts[k] for k in ("fedramp_id", "provider", "product")
                    }
                nameless.append(letter)
        older = catalog.older_agencies.get(agency.id, {})
        email = _text(older.get("email"))
        return {
            "agency_id": agency.id,
            "agency": agency.name,
            "abbreviation": agency.abbreviation,
            "parent_agency": agency.parent,
            "product_count": len(signed),
            "expired_product_count": sum(catalog.expired(x) for _, x in signed),
            "sub_agency_count": sum(a.parent_id == agency.id for a in catalog.agencies.values()),
            "product_count_with_sub_agencies": reach,
            "products": names(signed),
            "products_only_in_older_file": names(pair for pair in signed if pair[1].older),
            "products_in_review": [
                {
                    "fedramp_id": row.get("id"),
                    "provider": row.get("csp"),
                    "product": row.get("cso"),
                    "stage": row.get("status"),
                }
                for row in _dicts(older.get("procs"))
            ],
            "fedramp_contact_email": email,
            **({"fedramp_contact_label": "May be a person's mailbox."} if email else {}),
            **(
                {
                    "letters_for_unnamed_products": cast(JsonValue, nameless),
                    "letters_for_unnamed_products_label": _NO_PRODUCT,
                }
                if nameless
                else {}
            ),
            "website": agency.website,
            **agency.facts,
            "record_url": f"https://github.com/{_REPOSITORY}/blob/main/{_LETTERS}",
        }

    @staticmethod
    def _assessments(
        catalog: _Catalog, firms: Sequence[dict[str, Any]]
    ) -> tuple[dict[str, dict[str, bool]], dict[str, str], dict[str, set[str]], list[_Listing]]:
        """Products and listing names by firm ID, today's firm by product, and unmatched products.

        True means the daily listing names the firm, False that only the older file does. A product
        that moved to a new ID counts under the new one.
        """
        assessed: dict[str, dict[str, bool]] = {str(firm["id"]): {} for firm in firms}
        for firm in firms:
            for client in _dicts(firm.get("clients")):
                if item := catalog.products.get(str(client.get("id"))):
                    key = str(item.facts["replaced_by_fedramp_id"] or item.id)
                    assessed[str(firm["id"])][key] = False
        now: dict[str, str] = {}
        names: dict[str, set[str]] = defaultdict(set)
        unmatched: list[_Listing] = []
        for row in catalog.tables[_LISTINGS][1]:
            named = _dict(row.get("assessor"))
            item = catalog.products.get(str(row.get("ZD_frid_retro")))
            name = _text(named.get("name"))
            if not item or not name:
                continue
            if found := catalog.firm(name, named.get("assessorID")):
                assessed[str(found["id"])][item.id] = True
                names[str(found["id"])].add(name)
                now[item.id] = str(found["name"])
            else:
                unmatched.append(item)
        return assessed, now, names, unmatched

    def _search_assessors(self, catalog: _Catalog, options: AssessorSearch) -> AdapterResult:
        if catalog.older is None:
            raise UpstreamError(
                f"{catalog.lost} the file with the audit firms. products.search with "
                "assessor still finds the products that name a firm"
            )
        firms = [row for key, row in catalog.assessors.items() if key == str(row.get("id"))]
        _need(firms, _FIRM_COLUMNS, _OLDER)
        assessed, now, listed_names, unmatched = self._assessments(catalog, firms)
        notes = [
            f"Firm details come from an older FedRAMP file dated {catalog.older}. That file has no "
            "website or phone number for a firm.",
            "current_product_count covers products whose daily listing names the firm. "
            "product_count adds those that only the older file ties to it, delisted ones included. "
            "products_assessing is FedRAMP's own count and can differ.",
            "A product can name its firm before the audit is done, so check its status.",
        ]
        host = _host(options.query or "")

        def on_site(firm: dict[str, Any]) -> bool:
            domain = str(firm.get("email")).strip().casefold().rpartition("@")[2]
            return bool(host) and f".{domain}".endswith(f".{host}")

        if options.query:
            words = _company_words(options.query)

            def fits(*names: object) -> bool:
                return any(
                    _has_words(words, _tokens(str(name))) or (host and _named_in(host, name))
                    for name in names
                )

            firms = [
                firm
                for firm in firms
                if on_site(firm) or fits(firm.get("name"), *listed_names[str(firm["id"])])
            ]
            unmatched = [item for item in unmatched if fits(item.facts["assessor"])]
            if not firms:
                retry = "Search by the firm's name." if host else "Try fewer words."
                notes.insert(0, f"No audit firm in FedRAMP's list fits. {retry}")
        if unmatched:
            notes.append(
                "products_with_other_assessor_names lists products whose assessor name and ID "
                "match no firm in FedRAMP's list. They are not in any count here."
            )

        def product(key: str, current: bool) -> dict[str, JsonValue]:
            facts = catalog.products[key].facts
            return {
                **{k: facts[k] for k in ("fedramp_id", "provider", "product", "status")},
                "named_in": "daily listing" if current else "older file",
                **({"assessor_now": now[key]} if not current and key in now else {}),
            }

        firms.sort(key=lambda f: (-len(assessed[str(f["id"])]), str(f["name"]).casefold()))
        shown = firms[options.offset : options.offset + options.limit]
        if host and not all(on_site(firm) for firm in shown):
            notes.append(
                "FedRAMP does not list that web address for all firms here. Some match it only by "
                "name, so check the firm."
            )
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        for firm in shown:
            key, name = str(firm["id"]), _text(firm.get("name"))
            listed = [product(*pair) for pair in assessed[key].items()]
            listed.sort(
                key=lambda p: (
                    p["named_in"],
                    *(str(p[k]).casefold() for k in ("provider", "product")),
                )
            )
            facts: dict[str, JsonValue] = {
                "assessor_id": key,
                "assessor": name,
                "other_names_in_listings": [*sorted(listed_names[key] - {str(name)})],
                **(
                    {}
                    if _day(firm.get("accredited_since"))
                    else {"row_label": "Has no accreditation date, so it may not be an audit firm."}
                ),
                "contact_name": _text(firm.get("poc")),
                "contact_email": _text(firm.get("email")),
                "contact_label": "May be a person's name and mailbox.",
                "address": _text(firm.get("address")),
                "accredited_since": _shown_day(firm.get("accredited_since")),
                "founded": firm.get("founded"),
                "description": _text(firm.get("desc")),
                "consulting_services": _text(firm.get("services")),
                "consulting_clients": _text(firm.get("csps")),
                "other_frameworks": _text(firm.get("frameworks")),
                "logo_url": _text(firm.get("logo")),
                "products_assessing": firm.get("products_assessing"),
                "product_count": len(listed),
                "current_product_count": sum(assessed[key].values()),
                "products": cast(JsonValue, listed[: options.product_limit]),
                "record_url": f"https://github.com/{_REPOSITORY}/blob/main/{_OLDER}",
            }
            if len(listed) > options.product_limit and _MORE_PRODUCTS not in notes:
                notes.append(_MORE_PRODUCTS)
            rows.append(facts)
            items.append(
                Organization(
                    id=f"{self.provider_id}:assessor:{key}",
                    provider=self.provider_id,
                    title=name or key,
                    name=name or key,
                    description=_text(firm.get("desc")),
                    location=_text(firm.get("address")),
                    url=str(facts["record_url"]),
                    identifiers={"fedramp_assessor_id": key},
                    attributes=facts,
                )
            )
        result = self._paged(catalog, "assessors", rows, items, notes, len(firms), options)
        cast("dict[str, JsonValue]", result.data)["products_with_other_assessor_names"] = [
            {k: x.facts[k] for k in ("fedramp_id", "provider", "product", "status", "assessor")}
            for x in unmatched
        ]
        return result

    @staticmethod
    def _details(catalog: _Catalog, item: _Listing) -> dict[str, JsonValue]:
        """The rest of the listing that buyers and sellers use, as the vendor published it."""
        row = next(iter(catalog.rows(_LISTINGS, item.id)), {})
        older = next(iter(catalog.rows(f"{_OLDER} Products", item.id)), {})
        about, more = _dict(row.get("serviceIdentification")), _dict(row.get("serviceProperties"))
        assessor = _dict(row.get("assessor"))
        firm = catalog.firm(item.facts["assessor"], assessor.get("assessorID"))
        profile: dict[str, JsonValue] | None = None
        if firm:
            person = {"name": firm.get("poc"), **{k: firm.get(k) for k in ("email", "address")}}
            repeated = ("poc", "email", "address", "csp", "clients", "filter_classes")
            profile = {
                **{k: v for k, v in firm.items() if k not in repeated},
                "contact": _contact("Assessor", person),
            }
        return {
            "package_id": about.get("fedRampPackageId"),
            "acronym": about.get("serviceAcronym"),
            "logo_url": about.get("logo") or older.get("logo") or None,
            "trust_center": more.get("trustCenter"),
            "secure_configuration_guide": more.get("secureConfigurationGuidance"),
            "next_report_due": more.get("nextOngoingCertificationReportDate"),
            "third_party_services": row.get("thirdPartyInformationResources"),
            "advisors": row.get("advisors"),
            "assessor_profile": profile,
            "older_file": {k: older[k] for k in _OLDER_FACTS if k in older},
            "listing_sections": [*row],
        }

    def _get_product(self, catalog: _Catalog, options: ProductGet) -> AdapterResult:
        asked = options.fedramp_id.upper()
        item = catalog.products.get(asked)
        if item is None:
            if catalog.older_unread:
                raise UpstreamError(
                    f"The daily files name no product {options.fedramp_id}, and this call could "
                    "not read the older file, which has more. Try again"
                )
            near = catalog.related(asked)
            raise ResourceNotFound(
                f"FedRAMP's files name no product {options.fedramp_id}. "
                + (f"Try the related ID {near.id}" if near else "Find its ID with products.search")
            )

        def others(ids: Iterable[str] | None) -> list[JsonValue] | None:
            if ids is None:
                return None
            listed = [catalog.products[i].facts for i in ids]
            listed.sort(key=lambda f: (str(f["provider"]).casefold(), str(f["product"]).casefold()))
            return [
                {k: f[k] for k in ("fedramp_id", "provider", "product", "status")} for f in listed
            ]

        facts = self._facts(catalog, item)
        del facts["agencies"], facts["agencies_only_in_older_file"]
        facts |= {
            "description": item.description,
            "agency_authorizations": [self._letter(catalog, x) for x in item.letters],
            "authorizations_without_agency_name": item.unnamed,
            "older_agency_names_not_matched": list(item.unmatched),
            "agencies_no_longer_active": list(item.ended),
            "status_history": list(item.history),
            "services_covered": list(item.services),
            "uses_products": others(item.uses),
            "used_by_products": others(item.used_by),
            **self._details(catalog, item),
        }
        related = [
            {"agency": agency.label if agency else None, **_nameless_facts(row)}
            for row in catalog.nameless_letters()
            if _family(str(row.get("product_id"))) == _family(item.id)
            for agency in [catalog.agencies.get(str(row.get("agency_id")))]
        ]
        if related:
            facts["letters_under_related_id"] = cast(JsonValue, related)
            facts["letters_under_related_id_label"] = _RELATED_LETTERS
        if options.full_record:
            keys = [item.id, str(item.facts["earlier_fedramp_id"])]
            facts["published_rows"] = cast(
                JsonValue, {table: catalog.rows(table, *keys) for table in catalog.tables}
            )
        notes = self._product_notes(catalog, [item], item.letters)
        if not options.full_record:
            notes.append(
                "Set full_record to true for each letter, the service descriptions and every "
                "section named in listing_sections."
            )
        linked = (item.id, item.facts["earlier_fedramp_id"], item.facts["replaced_by_fedramp_id"])
        for key in catalog.products:
            if _family(key) == _family(item.id) and key not in linked:
                notes.append(f"FedRAMP also lists {key}, a related ID with its own agency letters.")
        if item.facts["certification_path"] == "Program" and not item.letters:
            notes.append("A program certification needs no agency, so agency_count can be zero.")
        return self._result(catalog, {"product": facts}, [self._product(item, facts)], notes)


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [FedrampMarketplaceAdapter(settings, http)]
