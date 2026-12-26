"""Who audits each US public company, which partner leads the audit, and who changed auditor.

The Public Company Accounting Oversight Board (PCAOB) makes every registered audit firm file a
Form AP for each audit report on a public company. It posts all of them as one zipped CSV file that
it updates daily. This module reads that file and builds the history of each company from it.

These rules hold everywhere.
- An amended form replaces the one it names. The file also marks the newest version of each form,
  but a few replaced forms still carry that mark.
- The history of a company runs by fiscal period, then by report date. After a merger the periods
  of two companies can alternate. When the order of report dates shows fewer changes, it counts.
- The auditor of a company has changed when one firm files for one period and another firm for the
  next, also when a firm comes back. When two firms file for one period, the change counts once
  the old firm files nothing later.
- A trust can use two firms side by side. So the auditor of a fund has changed only when no
  earlier firm files for a later period, and both firms must have audited the same series.
- Some firms file the audit of an employee plan as that of the employer. The name shows it.
- A few forms carry the number of another company. They count for the company they name.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import unicodedata
import zipfile
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from difflib import get_close_matches
from functools import lru_cache
from itertools import accumulate, groupby, pairwise
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Filing, Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import BulkFile, Memory, free_memory, read_file

_HOSTS = ("assets.pcaobus.org",)
_FILE = "https://assets.pcaobus.org/firm-filings/FirmFilings.zip"
_PAGE = "https://pcaobus.org/resources/auditorsearch"
_TERMS = "https://pcaobus.org/privacypolicy"
_SEC = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={}"
_MAX_FILE_BYTES = 40_000_000
_MAX_CSV_BYTES = 300_000_000
_CACHE_SECONDS = 21_600
_CURRENT_DAYS = 548  # Eighteen months. A yearly report can come some months late.
_MANY_MOVES = 10
_CLOSE = 0.84
_LICENSE = (
    f"PCAOB Terms of Use ({_TERMS}). They allow 'the use, publication, display or distribution of "
    "all or any portion' of forms and similar public materials, with attribution and without "
    "changes. They also forbid, without written consent, to 'sell, resell or otherwise exploit for "
    "any commercial purposes, the use of or access to a Website', and to use 'automated tools or "
    "similar data gathering and extraction methods'. The AuditorSearch page offers this file "
    "under 'Download the entire data set'. Read the terms before you reuse the data."
)

Facts = dict[str, JsonValue]
Kind = Literal["company", "fund", "employee_plan"]
KindOption = Literal["company", "fund", "employee_plan", "any"]

_KINDS: dict[str, Kind] = {
    "Issuer, other than Employee Benefit Plan or Investment Company": "company",
    "Investment Company": "fund",
    "Employee Benefit Plan": "employee_plan",
}
_KIND_NAMES = {
    "company": "public companies",
    "fund": "investment funds",
    "employee_plan": "employee benefit plans",
    "any": "companies, funds and plans",
}
# Short name used here to the published column. The ticker column is always empty.
_COLUMNS = {
    "form_id": "Form Filing ID",
    "latest": "Latest Form AP Filing",
    "firm_id": "Firm ID",
    "firm": "Firm Name",
    "firm_other_name": "Firm Other Name",
    "firm_country": "Firm Country",
    "certification_note": "Amendment Certified Firm Info",
    "kind": "Audit Report Type",
    "issuer_id": "Issuer ID",
    "issuer": "Issuer Name",
    "cik": "Issuer CIK",
    "series": "Audit Fund Series",
    "report": "Audit Report Date",
    "period": "Fiscal Period End Date",
    "last": "Engagement Partner Last Name",
    "first": "Engagement Partner First Name",
    "middle": "Engagement Partner Middle Name",
    "suffix": "Engagement Partner Suffix",
    "partner_id": "Engagement Partner ID",
    "partner_ids": "Engagement Partner Other Ids",
    "country": "Firm Issuing Country",
    "city": "Firm Issuing City",
    "state": "Firm Issuing State",
    "periods": "Audit Period Information",
    "dual_date": "Audit Dual Date",
    "second_last": "Secondary Engagement Partner Last Name",
    "second_first": "Secondary Engagement Partner First Name",
    "second_middle": "Secondary Engagement Partner Middle Name",
    "second_suffix": "Secondary Engagement Partner Suffix",
    "second_partner_id": "Secondary Engagement Partner ID",
    "second_partner_ids": "Secondary Engagement Partner Other Ids",
    "shared": "Audit Not Divided Percent Information",
    "small_count": "Number of Participants",
    "small_percent": "Participant Percentage",
    "small_range": "Participant Range",
    "divided": "Audit Divided Information",
    "signer_last": "Signed Last Name",
    "signer_first": "Signed First Name",
    "signed": "Signed Date",
    "signer_title": "Signed Business Title",
    "signer_capacity": "Signed Capacity",
    "signer_phone": "Signed Phone Number",
    "signer_email": "Signed Email Address",
    "original": "Original Firm Form ID",
    "amends": "Amends Firm Form ID",
    "filed": "Filing Date",
}
_AMENDED_PARTS = {
    "Amendment Firm Identification": "audit firm",
    "Amendment Audit Report": "audit report",
    "Amendment Other Firms": "whether other firms took part",
    "Amendment Divided Responsibility": "whether responsibility was divided",
    "Amendment Participants > 5%": "firms with 5% of the hours or more",
    "Amendment Participants < 5%": "firms with less than 5% of the hours",
    "Amendment Audit Divided": "firms that share responsibility",
    "Amendment Certified Firm": "signature",
}
_AT = {name: place for place, name in enumerate(_COLUMNS)}

_PARTNER_LABEL = "A person. The PCAOB publishes who leads each audit."
_SIGNER_LABEL = "A person who signed the form for the firm. The phone and email are for business."
_STATUS_LABEL = "A PCAOB code. Its data dictionary does not explain it."
_PLAN_LABEL = "The firm filed this as the audit of a company. The name says it is an employee plan."

# Two networks appear under a short and a long name.
_SHORT = {"ey": "ernstyoung", "pwc": "pricewaterhousecoopers"}
_NOISE = frozenset("the and inc incorporated corp corporation ltd limited llc llp plc pllc".split())
# These also start names, as in NV Energy, so they are dropped only at the end.
_ENDINGS = frozenset("co company lp pc pa na nv sa ag se spa ab asa sab cv".split())
_PLAN = re.compile(r"401\s*\(?\s*k|\bplan\W*$", re.IGNORECASE)
_CITY_WORDS = {"st": "saint", "ste": "sainte", "ft": "fort", "mt": "mount"}
_COUNTRIES = {
    "us": "unitedstates",
    "usa": "unitedstates",
    "unitedstatesofamerica": "unitedstates",
    "america": "unitedstates",
    "uk": "unitedkingdom",
    "greatbritain": "unitedkingdom",
    "england": "unitedkingdom",
    "uae": "unitedarabemirates",
    "taiwanprovinceofchina": "taiwan",
    "korearepublicof": "southkorea",
    "korea": "southkorea",
    "republicofkorea": "southkorea",
    "russianfederation": "russia",
    "holland": "netherlands",
    "hongkongsar": "hongkong",
    "hongkongchina": "hongkong",
    "turkiye": "turkey",
    "scotland": "unitedkingdom",
    "wales": "unitedkingdom",
}
# Forms from Canada leave the state empty.
_PROVINCES = frozenset(
    "ontario on quebec qc britishcolumbia bc alberta ab manitoba mb saskatchewan sk novascotia ns "
    "newbrunswick nb newfoundlandandlabrador newfoundland nl princeedwardisland pe".split()
)
_STATES = {code.casefold(): name.casefold() for name, code in US_STATES.items()} | {
    "pr": "puerto rico"
}
_STATE_NAMES = {name.replace(" ", "") for name in _STATES.values()}


@lru_cache(200_000)
def _plain(text: str) -> tuple[str, ...]:
    """The words of a name without accents and punctuation."""
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"\s/[a-z]{2,3}/?$", "", text)  # The SEC adds a state, as in CORP /DE/.
    text = re.sub(r"(?<=\b\w)\.(?=\w\b)|['’‘`\u00ad\u200b]", "", text)
    return tuple(re.findall(r"[^\W_]+", text))


def _without_ending(words: tuple[str, ...]) -> tuple[str, ...]:
    """The words of a company name without legal endings."""
    kept = [word for word in words if word not in _NOISE]
    while kept and kept[-1] in _ENDINGS:
        kept = kept[: -2 if kept[-2:] == ["de", "cv"] else -1]
    return tuple(kept) or words


def _words(text: str) -> tuple[str, ...]:
    return _without_ending(_plain(text))


def _joined(text: str) -> str:
    return "".join(_words(text))


def _rank(wanted: Sequence[str], words: Sequence[str]) -> int | None:
    """How well a name fits. 0 is the same name. None means it does not fit.

    Spaces do not count, so JP Morgan fits J P Morgan Chase. Ford does not fit Bedford.
    """
    needle, text = "".join(wanted), "".join(words)
    if needle == text:
        return 0
    edges = {0, *accumulate(map(len, words))}
    at = text.find(needle)
    while at >= 0:
        if at in edges and at + len(needle) in edges:
            return 1 if at == 0 else 2
        at = text.find(needle, at + 1)
    return 3 if set(wanted) <= set(words) else None


def _city(text: str) -> str:
    city = "".join(_CITY_WORDS.get(word, word) for word in _plain(text) if word != "the")
    return "newyork" if city in ("nyc", "newyorkcity") else city


def _country(text: str) -> str:
    country = "".join(word for word in _plain(text) if word != "the")
    return _COUNTRIES.get(country, country)


def _state(text: str) -> str:
    plain = re.sub(r"[^a-z]", "", text.casefold())
    return _STATES.get(plain, plain).replace(" ", "")


def _parts(city: str) -> list[str]:
    """Dallas and TX from Dallas, TX or Dallas TX."""
    parts = [part.strip() for part in city.split(",") if _plain(part)]
    head, _, tail = city.rpartition(" ")
    if (
        len(parts) == 1
        and head
        and len(tail.replace(".", "")) == 2
        and _state(tail) in _STATE_NAMES
    ):
        return [head, tail]
    return parts


def _has_letters(value: str | None) -> str | None:
    if value is not None and not _plain(value):
        raise ValueError("Use at least one letter or number of the name")
    return value


def _known_state(value: str | None) -> str | None:
    if value is not None and _state(value) not in _STATE_NAMES:
        raise ValueError("Use a US state such as TX or Texas. For other places use country")
    return value


_FIRM_HELP = (
    "Audit firm, by name or PCAOB firm ID. Short names such as EY and PwC work, and so do "
    "former names. A name finds every member firm of a network. An ID such as 42 finds one firm."
)
_KIND: KindOption = Field(
    default="company",
    description=(
        "company leaves out investment funds and employee benefit plans, which file as separate "
        "types. Set fund, employee_plan or any to read them. A plan with a new name counts as a "
        "new plan."
    ),
)
_OFFSET = Field(default=0, ge=0, le=100_000, description="Rows to skip, for paging.")


class _Office(BaseModel, extra="forbid", str_strip_whitespace=True):
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "City of the audit firm office that issued the report, such as Dallas, Dallas, TX or "
            "Toronto, Canada. This is not the city of the company."
        ),
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=30,
        description="US state of that office, such as TX or Texas.",
    )
    country: str | None = Field(
        default=None, min_length=2, max_length=60, description="Country of that office."
    )
    issuer_type: KindOption = _KIND

    _letters = field_validator("city", "country")(_has_letters)
    _us = field_validator("state")(_known_state)

    @model_validator(mode="after")
    def one_place(self) -> _Office:
        if self.state and self.country and _country(self.country) not in _HOME:
            raise ValueError("state is a US state. Leave it out for another country")
        return self


_HOME = ("unitedstates", "puertorico")


class AuditSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    company: str | None = Field(
        default=None,
        min_length=1,
        max_length=150,
        description=(
            "Name of the public company, fund or plan, now or before a name change. The file has "
            "no ticker symbols, so use the name or the CIK."
        ),
    )
    cik: str | None = Field(
        default=None,
        pattern=r"^0{0,9}[1-9]\d{0,9}$",
        description="SEC number of the company (CIK), such as 47217. Leading zeros do not matter.",
    )
    issuer_type: KindOption = _KIND
    history_limit: int = Field(
        default=12, ge=1, le=200, description="Past audits to list for each company, newest first."
    )
    history_offset: int = Field(
        default=0,
        ge=0,
        le=10_000,
        description="Newest audits to skip, to page through a long list.",
    )
    limit: int = Field(default=5, ge=1, le=25, description="Companies to return.")
    offset: int = _OFFSET

    _letters = field_validator("company")(_has_letters)

    @field_validator("cik", mode="before")
    @classmethod
    def plain_cik(cls, value: object) -> object:
        if isinstance(value, int | str) and not isinstance(value, bool):
            return re.sub(r"(?i)^cik[\s:#]*", "", str(value).strip())
        return value

    @model_validator(mode="after")
    def one_of_them(self) -> AuditSearch:
        if (self.company is None) == (self.cik is None):
            raise ValueError("Give either company or cik")
        return self


class ClientSearch(_Office):
    firm: str | None = Field(default=None, min_length=1, max_length=120, description=_FIRM_HELP)
    partner: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="Name of the partner who leads the audit, or the 10-digit partner ID.",
    )
    fiscal_year: int | None = Field(
        default=None,
        ge=2014,
        le=2100,
        description=(
            "Audits of fiscal periods that ended in this calendar year. Leave out for the clients "
            "of today."
        ),
    )
    include_old: bool = Field(
        default=False,
        description=(
            "Also list companies whose last audit report is more than 18 months old. Most of them "
            "were bought, closed or left the stock market."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return.")
    offset: int = _OFFSET

    _names = field_validator("firm", "partner")(_has_letters)


class _Window(_Office):
    filed_from: date | None = Field(
        default=None, description="First day the form of the new auditor or partner was filed."
    )
    filed_to: date | None = Field(
        default=None, description="Last day the form was filed. Default is the newest in the file."
    )

    @model_validator(mode="after")
    def in_order(self) -> _Window:
        if self.filed_from and self.filed_to and self.filed_from > self.filed_to:
            raise ValueError("filed_from must not be after filed_to")
        return self


class ChangeSearch(_Window):
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "City of the audit firm office, such as Dallas or Dallas, TX. With old_firm alone, it "
            "is the office that lost the client. Otherwise it is the office of the new report. "
            "state and country work the same way."
        ),
    )
    changed: Literal["auditor", "partner"] = Field(
        default="auditor",
        description="partner finds companies that kept the firm and got a new lead partner.",
    )
    old_firm: str | None = Field(
        default=None, min_length=1, max_length=120, description=f"The firm that left. {_FIRM_HELP}"
    )
    new_firm: str | None = Field(
        default=None, min_length=1, max_length=120, description=f"The firm that came. {_FIRM_HELP}"
    )
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return.")
    offset: int = _OFFSET

    _names = field_validator("old_firm", "new_firm")(_has_letters)


class FirmRank(_Window):
    firm: str | None = Field(default=None, min_length=1, max_length=120, description=_FIRM_HELP)
    sort: Literal["net_gained", "net_lost", "gained", "lost", "clients"] = Field(
        default="net_gained", description="Which firms come first."
    )
    limit: int = Field(default=20, ge=1, le=100, description="Firms to return.")
    offset: int = _OFFSET

    _names = field_validator("firm")(_has_letters)


@dataclass(slots=True, eq=False)
class _Form:
    """The newest version of one Form AP."""

    cells: tuple[str, ...]
    amended: tuple[str, ...]
    kind: Kind
    period: str
    report: str
    filed: str
    first_filed: str
    partner: str  # One key for all the IDs of a partner.

    def __getitem__(self, name: str) -> str:
        return self.cells[_AT[name]]

    @property
    def firm(self) -> str:
        return self["firm_id"]


@dataclass(slots=True, eq=False)
class _Issuer:
    forms: list[_Form]
    parts: list[list[_Form]]  # Cut at each change of auditor.
    names: list[str]  # Newest first.
    cik: str

    @property
    def last(self) -> _Form:
        return self.forms[-1]

    @property
    def kind(self) -> Kind:
        return self.last.kind

    def clients(self, forms: Sequence[_Form]) -> list[_Form]:
        """The last form of the auditor. Trusts and plans can use several firms at once."""
        if self.kind == "company":
            return [*forms[-1:]]
        return [*{form.firm: form for form in forms}.values()]


@dataclass(slots=True, eq=False)
class _Firm:
    name: str
    country: str
    names: dict[str, tuple[str, ...]] = field(default_factory=dict)  # Every name with its words.


@dataclass(slots=True, eq=False)
class _Change:
    issuer: _Issuer
    old: _Form
    new: _Form


@dataclass(slots=True, eq=False)
class _Register:
    issuers: dict[str, _Issuer]
    names: list[tuple[tuple[str, ...], str, _Issuer]]
    firms: dict[str, _Firm]
    auditor_changes: list[_Change]
    partner_changes: list[_Change]
    moves: Counter[tuple[str, str]]
    active: Counter[str]  # Clients of each firm today, of every type.
    first_day: str
    last_day: str
    current_from: str


Key = Callable[["_Form"], str]


def _cut(forms: Sequence[_Form], key: Key) -> list[list[_Form]]:
    """Split where nothing before the cut comes back after it."""
    last = {key(form): place for place, form in enumerate(forms)}
    parts: list[list[_Form]] = []
    reach = -1
    for place, form in enumerate(forms):
        if place > reach:
            parts.append([])
        parts[-1].append(form)
        reach = max(reach, last[key(form)])
    return parts


def _split(forms: Sequence[_Form], key: Key) -> list[list[_Form]]:
    """Split at each change of firm or partner. Someone who comes back is a change too."""
    if forms[-1].kind == "fund":
        return _cut(forms, key)
    by_report = sorted(forms, key=lambda form: (form.report, form.period, int(form["form_id"])))
    forms = min(
        forms, by_report, key=lambda order: sum(key(a) != key(b) for a, b in pairwise(order))
    )
    stretches: list[list[_Form]] = []
    before: set[str] = set()
    for _, group in groupby(forms, key=lambda form: form.period):
        same = [*group]
        now = {key(form) for form in same}
        if not stretches or (len(before) == len(now) == 1 and before != now):
            stretches.append([])
        stretches[-1] += same
        before = now
    return [part for stretch in stretches for part in _cut(stretch, key)]


def _partner(form: _Form) -> str:
    return form.partner


def _auditor(form: _Form) -> str:
    return form.firm


def _series(forms: Iterable[_Form]) -> set[str]:
    return {
        part
        for text in {form["series"] for form in forms}
        for one in _listed(text)
        for part in (one.get("FundSeriesID", ""), _joined(one.get("FundName", "")))
        if part
    }


def _auditor_parts(forms: Sequence[_Form]) -> list[list[_Form]]:
    """Split at each change of auditor. A trust can add a firm for a new series only."""
    parts = _split(forms, _auditor)
    if forms[-1].kind != "fund":
        return parts
    out = parts[:1]
    for part in parts[1:]:
        before, after = _series(out[-1]), _series(part)
        if before and after and not before & after:
            out[-1] += part
        else:
            out.append(part)
    return out


def _part_of(parts: Iterable[list[_Form]], form: _Form) -> list[_Form]:
    return next(part for part in parts if any(one is form for one in part))


def _stay(issuer: _Issuer, form: _Form) -> list[_Form]:
    """The forms of this firm for this issuer since its last change of auditor."""
    return [one for one in _part_of(issuer.parts, form) if one.firm == form.firm]


def _day(text: str, known: dict[str, str]) -> str:
    """An ISO date from 1/31/2017 12:00:00 AM."""
    if text not in known:
        found = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
        if not found:
            raise UpstreamError(f"The PCAOB file has a date that cannot be read: {text[:20]}")
        known[text] = f"{found[3]}-{int(found[1]):02d}-{int(found[2]):02d}"
    return known[text]


def _ids(text: str) -> list[str]:
    return [one for one in text.split("#^#") if one]


def _open(file: BulkFile) -> Iterator[list[str]]:
    """The rows of the zipped file, unpacked as they are read to save memory."""
    try:
        with zipfile.ZipFile(io.BytesIO(file.content)) as archive:
            tables = [i for i in archive.infolist() if i.filename.casefold().endswith(".csv")]
            if not tables:
                raise UpstreamError("The PCAOB archive has no CSV file inside")
            info = tables[0]
            if info.file_size > _MAX_CSV_BYTES:
                raise UpstreamError("The PCAOB file is larger than expected")
            with archive.open(info) as packed:
                yield from csv.reader(
                    io.TextIOWrapper(packed, "utf-8-sig", errors="replace", newline="")
                )
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError) as error:
        raise UpstreamError("The PCAOB returned a ZIP file that cannot be read") from error


def _forms(reader: Iterator[list[str]]) -> list[_Form]:
    """The newest version of every form. An amended form keeps the day of its first version."""
    head = next(reader, [])
    wanted = [*_COLUMNS.values(), *_AMENDED_PARTS]
    if missing := [column for column in wanted if column not in head]:
        raise UpstreamError(f"The PCAOB changed its file. Missing columns: {missing}")
    places = [head.index(column) for column in _COLUMNS.values()]
    flags = [(head.index(column), part) for column, part in _AMENDED_PARTS.items()]
    kept: dict[str, str] = {}  # Most values repeat, so keep each one once.
    days: dict[str, str] = {}
    filed: dict[str, str] = {}
    replaced: set[str] = set()
    same: dict[str, str] = {}

    def root(partner: str) -> str:
        while partner in same:
            partner = same[partner]
        return partner

    out: list[_Form] = []
    for row in reader:
        if len(row) != len(head):
            raise UpstreamError("The PCAOB returned a damaged file")
        cells = tuple(kept.setdefault(text, text) for text in (row[place] for place in places))
        filed[cells[_AT["form_id"]]] = _day(cells[_AT["filed"]], days)
        replaced.add(cells[_AT["amends"]])
        if cells[_AT["latest"]] != "1":
            continue
        kind = _KINDS.get(cells[_AT["kind"]])
        if kind is None:
            raise UpstreamError(f"The PCAOB added an issuer type: {cells[_AT['kind']][:80]}")
        if kind == "company" and _PLAN.search(cells[_AT["issuer"]]):
            kind = "employee_plan"
        partner = cells[_AT["partner_id"]]
        for other in _ids(cells[_AT["partner_ids"]]):
            if root(other) != root(partner):
                same[root(other)] = root(partner)
        out.append(
            _Form(
                cells=cells,
                amended=tuple(part for place, part in flags if row[place] == "true"),
                kind=kind,
                period=_day(cells[_AT["period"]], days),
                report=_day(cells[_AT["report"]], days),
                filed=_day(cells[_AT["filed"]], days),
                first_filed="",
                partner=partner,
            )
        )
    out = [form for form in out if form["form_id"] not in replaced]
    for form in out:
        form.first_filed = filed.get(form["original"], form.filed)
        form.partner = root(form.partner)
    if not out:
        raise UpstreamError("The PCAOB file has no forms")
    return out


def _tidy(text: str) -> str:
    return " ".join(re.sub("[\u00ad\u200b]", "", text).split())


def _grouped(forms: Iterable[_Form]) -> dict[str, list[_Form]]:
    """Forms by issuer. Plans file under the CIK of the employer, so their name counts too."""
    known: dict[str, set[str]] = defaultdict(set)
    spelled: dict[str, str] = {}
    keyed: list[tuple[str, str, _Form]] = []
    for form in forms:
        name = form["issuer"]
        if name not in spelled:
            spelled[name] = _joined(name)
        cik = form["cik"].lstrip("0")
        if cik and form.kind != "employee_plan":
            known[spelled[name]].add(cik)
        keyed.append((cik, spelled[name], form))
    groups: dict[str, list[_Form]] = defaultdict(list)
    for cik, name, form in keyed:
        if form.kind == "employee_plan":
            groups[f"plan:{cik}:{name}"].append(form)
            continue
        if not cik and len(known[name]) == 1:  # The same name has one CIK on other forms.
            cik = next(iter(known[name]))
        groups[cik or f"name:{name}"].append(form)
    # One odd report can carry the number of another company. It goes to the company it names.
    for cik, group in [*groups.items()]:
        for before, form, after in [*zip(group, group[1:], group[2:], strict=False)]:
            name, usual = spelled[form["issuer"]], spelled[before["issuer"]]
            others = known[name] - {cik}
            if (
                form.kind == "company"
                and before.firm == after.firm != form.firm
                and name != usual == spelled[after["issuer"]]
                and len(others) == 1
                and sum(spelled[one["issuer"]] == name for one in group) == 1
            ):
                group.remove(form)
                home = groups[others.pop()]
                home.append(form)
                home.sort(key=_order)
    return groups


def _order(form: _Form) -> tuple[str, str, int]:
    return form.period, form.report, int(form["form_id"])


def _parse(file: BulkFile) -> _Register:
    forms = _forms(_open(file))
    forms.sort(key=_order)
    issuers: dict[str, _Issuer] = {}
    names: list[tuple[tuple[str, ...], str, _Issuer]] = []
    changes: list[_Change] = []
    partners: list[_Change] = []
    for key, group in _grouped(forms).items():
        # Some partners have two IDs that no form links. One name at one firm is one partner here.
        known: dict[tuple[str, ...], str] = {}
        for form in group:
            called = (form.firm, *_plain(_person(form, short=True)))
            form.partner = known.setdefault(called, form.partner)
        parts = _auditor_parts(group)
        group = [form for part in parts for form in part]
        names_used = [*dict.fromkeys(_tidy(form["issuer"]) for form in reversed(group))]
        cik = key.removeprefix("plan:").partition(":")[0]
        cik = cik if cik.isdecimal() else ""
        issuer = issuers[key] = _Issuer(group, parts, names_used, cik)
        seen = {_words(name): name for name in reversed(names_used)}
        names += [(words, name, issuer) for words, name in seen.items()]
        changes += [_Change(issuer, old[-1], new[0]) for old, new in pairwise(parts)]
        for part in parts:
            stays: dict[str, list[_Form]] = defaultdict(list)
            for form in part:
                stays[form.firm].append(form)
            for stay in stays.values():
                partners += [
                    _Change(issuer, old[-1], new[0])
                    for old, new in pairwise(_split(stay, _partner))
                ]
    firms: dict[str, _Firm] = {}
    for form in sorted(forms, key=lambda form: (form.filed, int(form["form_id"])), reverse=True):
        name = _tidy(form["firm"])
        firm = firms.get(form.firm)
        if firm is None:
            firm = firms[form.firm] = _Firm(name, form["firm_country"])
        for one in (name, _tidy(form["firm_other_name"])):
            if one not in firm.names and re.search(r"[^\W\d]{2}", one):
                firm.names[one] = _words(one)
    last_day = max(form.filed for form in forms)
    current_from = (date.fromisoformat(last_day) - timedelta(_CURRENT_DAYS)).isoformat()
    return _Register(
        issuers=issuers,
        names=names,
        firms=firms,
        auditor_changes=changes,
        partner_changes=partners,
        moves=Counter((change.old.firm, change.new.firm) for change in changes),
        active=Counter(
            form.firm
            for issuer in issuers.values()
            for form in issuer.clients(issuer.parts[-1])
            if form.report >= current_from
        ),
        first_day=min(form.first_filed for form in forms),
        last_day=last_day,
        current_from=current_from,
    )


def _person(form: _Form, prefix: str = "", short: bool = False) -> str:
    parts = ("first", "last") if short else ("first", "middle", "last", "suffix")
    return _tidy(" ".join(form[prefix + part] for part in parts))


def _filled(facts: Facts) -> Facts:
    return {name: value for name, value in facts.items() if value not in (None, "", [])}


def _listed(text: str) -> list[dict[str, str]]:
    """The entries of a column that holds JSON."""
    try:
        found = json.loads(text) if text else []
    except json.JSONDecodeError as error:
        raise UpstreamError("The PCAOB file has a list that cannot be read") from error
    return [{str(k): _tidy(str(v or "")) for k, v in one.items()} for one in found]


def _percent(number: str, span: str) -> str:
    return f"{number}%" if number else span


def _others(text: str) -> list[JsonValue]:
    """Other firms with 5% of the audit hours or more, or firms that share responsibility."""
    out: list[JsonValue] = []
    for one in _listed(text):
        share = _percent(one.get("Percentage", ""), one.get("Range", ""))
        divided = "AuditorName" in one
        measure = one.get("OtherCriterion") or one.get("Criterion", "")
        amount = one.get("DollarAmount", "")
        out.append(
            _filled(
                {
                    "firm": one.get("AuditorName") or one.get("FirmName"),
                    "firm_id": one.get("FirmID"),
                    "firm_id_label": "The form says this firm has no PCAOB ID."
                    if one.get("IsNoFirmID") in ("1", "true")
                    else None,
                    "city": one.get("City"),
                    "state": one.get("State"),
                    "country": one.get("Country"),
                    "firm_status": one.get("FirmStatus"),
                    "firm_status_label": _STATUS_LABEL if one.get("FirmStatus") else None,
                    "share_of_hours": None if divided else share,
                    "measure": measure,
                    "share_of_measure": share if divided else None,
                    "amount_usd": int(amount) if amount.isdecimal() else None,
                }
            )
        )
    return out


def _brief(form: _Form) -> Facts:
    """One line of the history."""
    return _filled(
        {
            "period_end": form.period,
            "report_date": form.report,
            "firm": _tidy(form["firm"]),
            "firm_id": form.firm,
            "partner": _person(form),
            "partner_id": form["partner_id"],
            "office_city": form["city"],
            "office_state": form["state"],
            "office_country": form["country"],
            "company_name_then": _tidy(form["issuer"]),
            "fund_series": [one.get("FundName", "") for one in _listed(form["series"])],
            "filed": form.first_filed,
            "form_id": form["form_id"],
        }
    )


def _audit(form: _Form) -> Facts:
    """Every published fact of one form."""
    days: dict[str, str] = {}
    second = _person(form, "second_")
    number = form["small_count"]
    original = form["original"]
    return _filled(
        {
            "period_end": form.period,
            "report_date": form.report,
            "firm": _tidy(form["firm"]),
            "firm_other_name": _tidy(form["firm_other_name"]),
            "firm_id": form.firm,
            "firm_country": form["firm_country"],
            "partner": _person(form),
            "partner_label": _PARTNER_LABEL,
            "partner_id": form["partner_id"],
            "partner_earlier_ids": [*_ids(form["partner_ids"])],
            "office_city": form["city"],
            "office_state": form["state"],
            "office_country": form["country"],
            "periods_audited": _tidy(form["periods"]),
            "second_report_date": form["dual_date"],
            "second_report_partner": second,
            "second_report_partner_id": form["second_partner_id"],
            "second_report_partner_earlier_ids": [*_ids(form["second_partner_ids"])],
            "other_firms": _others(form["shared"]),
            "small_firm_count": int(number) if number.isdecimal() else None,
            "small_firms_share_of_hours": _percent(form["small_percent"], form["small_range"]),
            "firms_sharing_responsibility": _others(form["divided"]),
            "fund_series": [
                _filled({"name": one.get("FundName"), "series_id": one.get("FundSeriesID")})
                for one in _listed(form["series"])
            ],
            "signed_by": _tidy(f"{form['signer_first']} {form['signer_last']}"),
            "signer_title": _tidy(form["signer_title"]),
            "signer_capacity": form["signer_capacity"],
            "signer_phone": _tidy(form["signer_phone"]),
            "signer_email": _tidy(form["signer_email"]),
            "signer_label": _SIGNER_LABEL,
            "signed": _day(form["signed"], days),
            "filed": form.first_filed,
            "amended": form.filed if original else None,
            "amended_parts": [*form.amended] if original else None,
            "amendment_note": _tidy(form["certification_note"]),
            "replaces_form_id": form["amends"],
            "original_form_id": original,
            "form_id": form["form_id"],
        }
    )


def _identity(issuer: _Issuer, form: _Form) -> Facts:
    cik, now = issuer.cik, issuer.names[0]
    return _filled(
        {
            "company": now,
            "issuer_type": form.kind,
            "issuer_type_label": _PLAN_LABEL if _KINDS[form["kind"]] != form.kind else None,
            "cik": cik,
            "cik_label": None if cik else "The forms give no SEC number.",
            "other_names": [*issuer.names[1:]],
            "issuer_id": form["issuer_id"],
            "sec_filings_url": _SEC.format(cik.zfill(10)) if cik else None,
        }
    )


def _since(issuer: _Issuer, form: _Form) -> Facts:
    """Since when this firm and this partner lead the audit, as far as the file goes back."""
    stay = _stay(issuer, form)
    led = _part_of(_split(stay, _partner), form)
    mine = {one.period for one in led if one.partner == form.partner}
    first = min(one.period for one in stay)
    earliest = all(one.firm == form.firm or one.period >= first for one in issuer.forms)
    firms: dict[str, set[str]] = defaultdict(set)
    for one in _part_of(issuer.parts, form):
        firms[one.period].add(one.firm)
    shared = max((period for period, those in firms.items() if len(those) > 1), default="")
    label = None
    if form.kind == "fund" and len(set().union(*firms.values())) > 1:
        label = "More than one firm files for this fund. Each can audit its own series."
    elif shared:
        label = f"More than one firm filed for the same period, last for the one to {shared}."
    return _filled(
        {
            "auditor_since_period": first,
            "auditor_since_label": "The file has no earlier auditor, so the firm may have started "
            "before this period."
            if earliest
            else None,
            "auditor_periods": len({one.period for one in stay}),
            "partner_since_period": min(mine),
            "partner_periods": len(mine),
            "several_firms_label": label,
        }
    )


def _auditors(issuer: _Issuer) -> list[JsonValue]:
    """Each firm with its partners, newest first."""
    out: list[JsonValue] = []
    for part in reversed(issuer.parts):
        stays: dict[str, list[_Form]] = defaultdict(list)
        for form in part:
            stays[form.firm].append(form)
        for stay in sorted(stays.values(), key=lambda forms: forms[-1].period, reverse=True):
            led: dict[str, list[_Form]] = defaultdict(list)
            for form in stay:
                led[form.partner].append(form)
            out.append(
                {
                    "firm": _tidy(stay[-1]["firm"]),
                    "firm_id": stay[-1].firm,
                    "first_period": min(form.period for form in stay),
                    "last_period": max(form.period for form in stay),
                    "reports": len(stay),
                    "partners": [
                        {
                            "partner": _person(forms[-1]),
                            "partner_id": forms[-1]["partner_id"],
                            "first_period": min(form.period for form in forms),
                            "last_period": max(form.period for form in forms),
                            "reports": len(forms),
                        }
                        for forms in sorted(
                            led.values(), key=lambda forms: forms[-1].period, reverse=True
                        )
                    ],
                }
            )
    return out


def _in_region(form: _Form, where: _Office) -> bool:
    """Whether the office is in the state and country, with those typed after the city."""

    def fits(place: str) -> bool:
        plain = "".join(_plain(place))
        return (
            _state(place) == _state(form["state"])
            or _country(place) == _country(form["country"])
            or (form["country"] == "Canada" and plain in _PROVINCES)
            or plain in {"".join(_plain(part)) for part in form["city"].split(",")[1:]}
        )

    return (
        (not where.state or _state(form["state"]) == _state(where.state))
        and (not where.country or _country(form["country"]) == _country(where.country))
        and all(map(fits, _parts(where.city or "")[1:]))
    )


def _in_office(form: _Form, where: _Office) -> bool:
    if where.city and _city(form["city"].split(",")[0]) != _city(_parts(where.city)[0]):
        return False
    return _in_region(form, where)


def _of_kind(kind: Kind, where: _Office | AuditSearch) -> bool:
    return where.issuer_type in ("any", kind)


def _shortened(words: tuple[str, ...]) -> tuple[str, ...]:
    """The words with EY for Ernst & Young and PwC for PricewaterhouseCoopers."""
    for short, long in _SHORT.items():
        for start in range(len(words)):
            for end in range(start + 1, len(words) + 1):
                if "".join(words[start:end]) == long:
                    return (*words[:start], short, *words[end:])
    return words


def _firm_ids(register: _Register, typed: str, notes: list[str]) -> set[str]:
    """The firms with this ID or name. A short or misspelled name finds the nearest one."""
    firms = register.firms
    typed = typed.rstrip(".")
    if typed.isdecimal():
        number = typed.lstrip("0")
        if number not in firms:
            notes.append(f"No form in the file has firm ID {number}.")
        return {number} & set(firms)

    def named(wanted: tuple[str, ...]) -> set[str]:
        short = _shortened(wanted)
        return {
            number
            for number, firm in firms.items()
            for words in firm.names.values()
            if _rank(wanted, words) is not None or _rank(short, _shortened(words)) is not None
        }

    words = _words(typed)
    found = named(words)
    # KPMG US and PwC Canada name a country that is not part of the name of the firm.
    for size in range(1, min(len(words), 4)):
        country = _country(" ".join(words[-size:]))
        local = {number for number, firm in firms.items() if _country(firm.country) == country}
        rest = _without_ending(words[:-size])
        if local and not found & local and (there := named(rest) & local):
            found = there
            place = firms[min(there)].country
            notes.append(f"{typed} was read as {' '.join(rest).upper()} in {place}.")
    if not found:
        whole = "".join(words)
        spelled = {
            "".join(one): name for firm in firms.values() for name, one in firm.names.items()
        }
        near = [one for one in spelled if len(whole) > 3 and one.startswith(whole)]
        near = near or get_close_matches(whole, spelled, n=1, cutoff=_CLOSE)
        if near:
            called = [spelled[one] for one in near]
            found = {number for name in called for number in named(_words(name))}
            which = (
                f"name, {called[0]}" if len(called) == 1 else f"names, {' and '.join(called[:3])}"
            )
            notes.append(
                f"No firm is called {typed}. These rows are for the nearest "
                + f"{which}.".replace("..", ".")
            )
        else:
            notes.append(
                f"No audit firm in the file is called {typed}. Only firms that audit public "
                "companies are in it."
            )
    if len(found) > 1:
        notes.append(f"{len(found)} firms fit {typed}. Use one firm_id to read one firm.")
    return found


def _matched(register: _Register, ids: Iterable[str], count: Counter[str]) -> list[JsonValue]:
    """Which firms a typed name found, the ones with the most rows first."""
    with_rows = [number for number in ids if count[number]]
    ordered = sorted(with_rows or ids, key=lambda number: (-count[number], int(number)))
    return [
        {
            "firm": register.firms[number].name,
            "firm_id": number,
            "country": register.firms[number].country,
            "rows": count[number],
        }
        for number in ordered[:20]
    ]


def _place(where: _Office) -> str:
    return ", ".join(filter(None, (where.city, where.state, where.country)))


def _office_note(forms: Sequence[_Form], where: _Office, narrow: bool) -> str:
    """Offices to try when none in the asked place fits. narrow means a firm or partner is set."""
    tried = f"No office in {_place(where)} fits."
    cities = {_city(form["city"]): form["city"] for form in forms if where.city}
    close = get_close_matches(_city(_parts(where.city or "")[0]), cities, 3, 0.8) if cities else []
    near = [form for form in forms if _city(form["city"]) in close]
    if not near and (where.state or where.country or len(_parts(where.city or "")) > 1):
        near = [form for form in forms if _in_region(form, where)]
    if not near and not narrow:
        return tried
    count = Counter(
        f"{form['city'].title()} ({form['state'] or form['country']})" for form in near or forms
    )
    names = [name for name, _ in count.most_common(6)]
    return f"{tried} Offices that do include {', '.join(names)}."


def _more(number: int, kind: Kind) -> str:
    return f"{number:,} of type {kind} also fit. Set issuer_type to {kind} or any."


def _moment(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(tzinfo=UTC)


def _alike(register: _Register, change: _Change) -> bool:
    """Whether both firm names start with the same word, with EY read as Ernst & Young."""
    old, new = (
        _shortened(_words(register.firms[form.firm].name))[0] for form in (change.old, change.new)
    )
    return old == new


_AMEND_NOTE = "An amended form replaces the earlier version, and only the newest version is used."
_SOURCE_NOTE = (
    f"Audit firms file these forms with the PCAOB themselves. {_AMEND_NOTE} The file has no "
    "ticker symbols and no private companies. The PCAOB publishes the partners and signers as "
    "part of their work."
)
_CHANGE_NOTE = (
    "A change counts when one firm or partner has one fiscal period and another has the next, also "
    "when a former one comes back. When two firms file for one period, it counts once the old firm "
    "files nothing later. A fund can use several firms at once, so there the old firm must have "
    "stopped, and both firms must have audited the same series. The form comes with the first "
    "report of the new auditor, often months after the company chose it. A company tells the SEC "
    "sooner, on Form 8-K under item 4.01."
)


class AuditFirmsAdapter(SourceAdapter):
    provider_id = "pcaob-form-ap"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory(_CACHE_SECONDS)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"audits.search", "clients.search", "changes.search", "firms.rank"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="PCAOB Audit Firms and Partners",
            description=(
                "The audit firm and lead partner of every US public company, investment fund and "
                "listed employee plan, with who changed auditor and which firms win clients."
            ),
            homepage=_PAGE,
            license=_LICENSE,
            attribution="Source: Public Company Accounting Oversight Board, www.pcaobus.org",
            capabilities=(
                CapabilityDescriptor(
                    id="audits.search",
                    summary=(
                        "Who audits this public company, which partner leads the audit, since "
                        "when, and when did the auditor or partner change?"
                    ),
                    input_model=AuditSearch,
                ),
                CapabilityDescriptor(
                    id="clients.search",
                    summary=(
                        "Which public companies does this audit firm, office or partner audit? "
                        "Search by firm, city, state, partner or fiscal year."
                    ),
                    input_model=ClientSearch,
                ),
                CapabilityDescriptor(
                    id="changes.search",
                    summary=(
                        "Which public companies changed auditor or audit partner lately, from "
                        "which firm to which firm?"
                    ),
                    input_model=ChangeSearch,
                ),
                CapabilityDescriptor(
                    id="firms.rank",
                    summary=(
                        "Which audit firms gained or lost the most public company clients between "
                        "two dates, and how many clients does each firm have?"
                    ),
                    input_model=FirmRank,
                ),
            ),
        )

    async def _load(self) -> _Register:
        file = await read_file(
            self._http,
            self._settings,
            provider="The PCAOB",
            url=_FILE,
            allowed_hosts=_HOSTS,
            max_bytes=_MAX_FILE_BYTES,
        )
        register = await asyncio.to_thread(_parse, file)
        free_memory()
        return register

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        calls: dict[str, tuple[type[BaseModel], Callable[..., AdapterResult]]] = {
            "audits.search": (AuditSearch, self._audits),
            "clients.search": (ClientSearch, self._clients),
            "changes.search": (ChangeSearch, self._changes),
            "firms.rank": (FirmRank, self._firms),
        }
        model, call = calls.get(capability_id, (None, None))
        if model is None or call is None or not isinstance(options, model):
            raise UpstreamError(f"{self.provider_id} has no {capability_id}")
        register = await self._memory.remember("forms", self._load)
        return await asyncio.to_thread(call, register, options)

    def _reply(
        self,
        register: _Register,
        key: str,
        rows: list[Facts],
        items: Sequence[Primitive],
        total: int,
        offset: int,
        notes: Sequence[str],
        extra: Facts | None = None,
    ) -> AdapterResult:
        end = offset + len(rows)
        notes = [*notes]
        if not rows and total:
            notes.insert(0, f"The offset is past the last of {total:,} rows.")
        return AdapterResult(
            data={
                key: [*rows],
                "count": len(rows),
                "total": total,
                **(extra or {}),
                "file_covers": f"Forms filed from {register.first_day} to {register.last_day}",
                "note": " ".join(dict.fromkeys([*notes, _SOURCE_NOTE])),
            },
            primitives=[*items],
            source_urls=[_FILE, _PAGE],
            page=Page(total=total, next_cursor=str(end) if rows and end < total else None),
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    def _filing(self, name: str, form: _Form, facts: Facts, title: str) -> Filing:
        cik = str(facts.get("cik") or "")
        return Filing(
            id=f"{self.provider_id}:form:{form['form_id']}",
            provider=self.provider_id,
            title=title,
            summary=f"{_person(form)} led the audit for {_tidy(form['firm'])}. The report on the "
            f"period to {form.period} is dated {form.report}.",
            url=_PAGE,
            identifiers={"form_ap_id": form["form_id"], "pcaob_firm_id": form.firm}
            | ({"cik": cik} if cik else {}),
            published_at=_moment(form.first_filed),
            updated_at=_moment(form.filed),
            entity_name=name,
            form_type="Form AP",
            filed_at=_moment(form.first_filed),
            period_end=_moment(form.period),
            attributes=facts,
        )

    # audits.search

    @staticmethod
    def _find(
        register: _Register, options: AuditSearch, notes: list[str]
    ) -> list[tuple[_Issuer, str]]:
        """Issuers that fit, each with the name that fits. The nearest name comes first."""
        if options.cik is not None:
            cik = options.cik.lstrip("0")
            found = [
                (issuer, issuer.names[0])
                for key, issuer in register.issuers.items()
                if key == cik or key.startswith(f"plan:{cik}:")
            ]
            found.sort(key=lambda pair: (pair[0].kind == "employee_plan", pair[1]))
            return found
        wanted = _words(options.company or "")
        ranks: dict[int, tuple[int, _Issuer, str]] = {}
        for words, name, issuer in register.names:
            rank = _rank(wanted, words)
            if rank is not None and (id(issuer) not in ranks or rank < ranks[id(issuer)][0]):
                ranks[id(issuer)] = rank, issuer, name
        if not any(_of_kind(issuer.kind, options) for _, issuer, _ in ranks.values()):
            spelled: dict[str, list[tuple[_Issuer, str]]] = defaultdict(list)
            for words, name, issuer in register.names:
                if _of_kind(issuer.kind, options):
                    spelled["".join(words)].append((issuer, name))
            near = get_close_matches("".join(wanted), spelled, n=5, cutoff=_CLOSE)
            if near:
                notes.append(f"No name fits {options.company}. These are the nearest spellings.")
                pairs = {
                    id(issuer): (issuer, name) for one in near for issuer, name in spelled[one]
                }
                return [*pairs.values(), *((issuer, name) for _, issuer, name in ranks.values())]
        # The same name today comes first, then companies that still file, then the shortest name.
        ordered = sorted(
            ranks.values(),
            key=lambda hit: (
                hit[0],
                hit[0] == 0 and hit[2] != hit[1].names[0],
                hit[1].last.report < register.current_from,
                hit[2] != hit[1].names[0],
                len(hit[2]),
                hit[2],
            ),
        )
        return [(issuer, name) for _, issuer, name in ordered]

    def _audits(self, register: _Register, options: AuditSearch) -> AdapterResult:
        notes: list[str] = []
        everything = self._find(register, options, notes)
        found = [pair for pair in everything if _of_kind(pair[0].kind, options)]
        others = Counter(
            issuer.kind for issuer, _ in everything if not _of_kind(issuer.kind, options)
        )
        rows: list[Facts] = []
        items: list[Primitive] = []
        for issuer, name in found[options.offset : options.offset + options.limit]:
            last = issuer.last
            facts = _identity(issuer, last)
            if name != issuer.names[0]:
                facts["name_that_fits"] = name
            if last.report < register.current_from:
                facts["old_label"] = (
                    f"The last audit report here is from {last.report}. The company may have been "
                    "bought, closed or left the stock market."
                )
            latest = _audit(last)
            history = [_brief(form) for form in reversed(issuer.forms)]
            facts |= _since(issuer, last)
            facts["latest_audit"] = latest
            facts["auditors"] = _auditors(issuer)
            start = options.history_offset
            facts["audits"] = [*history[start : start + options.history_limit]]
            facts["audit_count"] = len(history)
            rows.append(facts)
            brief = {k: v for k, v in facts.items() if k not in ("latest_audit", "audits")}
            title = f"{issuer.names[0]}, audited by {latest['firm']}"
            items.append(self._filing(issuer.names[0], last, brief | latest, title))
        asked = options.company or f"CIK {options.cik}"
        if not found:
            notes.append(
                f"No {_KIND_NAMES[options.issuer_type]} in the file fit {asked}. A ticker does not "
                "work here. Private companies are not in the file, and neither is a company whose "
                "audits ended before 2017."
            )
        for kind, number in others.items():
            notes.append(_more(number, kind))
        end = options.history_offset + options.history_limit
        most = max((cast(int, facts["audit_count"]) for facts in rows), default=0)
        if most > end:
            notes.append(
                "Older audits are left out of audits. Raise history_limit, up to 200, or set "
                f"history_offset to {end} for the next ones."
            )
        if rows and options.history_offset >= most:
            notes.append(f"history_offset is past the last of {most:,} audits.")
        if len(found) > 1 and options.company:
            notes.append("Several names fit. Check the CIK before you pick one.")
        return self._reply(register, "companies", rows, items, len(found), options.offset, notes)

    # clients.search

    def _clients(self, register: _Register, options: ClientSearch) -> AdapterResult:
        notes: list[str] = []
        ids = _firm_ids(register, options.firm, notes) if options.firm else None
        partner = _partner_test(options.partner) if options.partner else None
        year = str(options.fiscal_year) if options.fiscal_year else ""

        def fits(form: _Form) -> bool:
            return (ids is None or form.firm in ids) and (partner is None or partner(form))

        hits: list[tuple[_Issuer, _Form]] = []
        kinds: Counter[Kind] = Counter()
        elsewhere: list[_Form] = []
        old = 0
        for issuer in register.issuers.values():
            forms = issuer.parts[-1]
            if year:
                forms = [form for form in issuer.forms if form.period[:4] == year and fits(form)]
                forms = [form for form in forms if _in_office(form, options)] or forms
            for form in issuer.clients(forms):
                if not fits(form):
                    continue
                asked = _of_kind(form.kind, options)
                if not (year or options.include_old) and form.report < register.current_from:
                    old += asked and _in_office(form, options)
                elif not _in_office(form, options):
                    elsewhere += [form] if asked else []
                elif not asked:
                    kinds[form.kind] += 1
                else:
                    hits.append((issuer, form))
        hits.sort(key=lambda hit: (hit[1].report, int(hit[1]["form_id"])), reverse=True)
        rows: list[Facts] = []
        items: list[Primitive] = []
        for issuer, form in hits[options.offset : options.offset + options.limit]:
            facts = _identity(issuer, form) | _audit(form) | _since(issuer, form)
            rows.append(facts)
            title = f"{facts['company']}, audited by {facts['firm']}"
            items.append(self._filing(str(facts["company"]), form, facts, title))
        extra: Facts = {}
        if ids:
            extra["firms_matched"] = _matched(register, ids, Counter(f.firm for _, f in hits))
        if not hits:
            if ids is None or ids:
                notes.append(f"No {_KIND_NAMES[options.issuer_type]} fit this search.")
            if elsewhere and _place(options):
                notes.append(_office_note(elsewhere, options, bool(options.firm or partner)))
            if partner and not elsewhere and not old and not kinds:
                notes.append(self._partner_note(register, options, partner, fits))
        if old:
            notes.append(
                f"{old:,} more fit, but the last report is more than 18 months old. Set "
                "include_old to true to list them."
            )
        for kind, number in kinds.items():
            notes.append(_more(number, kind))
        if options.fiscal_year and options.fiscal_year < 2017:
            notes.append("The forms start in 2017, so the file has few earlier periods.")
        if year > register.last_day[:4]:
            notes.append(f"The file ends on {register.last_day}.")
        notes.append(
            "Each row is the newest audit report of one client. Newest reports come first."
        )
        return self._reply(
            register, "clients", rows, items, len(hits), options.offset, notes, extra
        )

    @staticmethod
    def _partner_note(
        register: _Register,
        options: ClientSearch,
        partner: Callable[[_Form], bool],
        fits: Callable[[_Form], bool],
    ) -> str:
        """Why a partner has no rows. The partner may have led earlier audits only."""
        led = [form for one in register.issuers.values() for form in one.forms if partner(form)]
        if not led and (options.partner or "").isdecimal():
            return "No form in the file has this partner ID."
        if not led:
            return "No form in the file has this partner. Try the last name alone."
        same = [
            form
            for form in led
            if fits(form) and _in_office(form, options) and _of_kind(form.kind, options)
        ]
        if not same:
            return "The partner is in the file, but not with this firm, place or issuer type."
        last = max(same, key=lambda form: form.report)
        return (
            f"The partner led such audits up to the report of {last.report}, and other partners "
            f"or firms have filed since. Set fiscal_year to {last.period[:4]} to list the last one."
        )

    # changes.search and firms.rank

    @staticmethod
    def _window(register: _Register, options: _Window, days: int) -> tuple[str, str]:
        end = (options.filed_to or date.fromisoformat(register.last_day)).isoformat()
        first = (options.filed_from or date.fromisoformat(end) - timedelta(days)).isoformat()
        return first, max(first, end)

    @staticmethod
    def _window_notes(register: _Register, first: str, end: str) -> list[str]:
        if end < register.first_day or first > register.last_day:
            return ["The file has no forms from these dates."]
        if first < register.first_day:
            return [f"The file starts on {register.first_day}, so earlier changes are missing."]
        return []

    def _changes(self, register: _Register, options: ChangeSearch) -> AdapterResult:
        notes: list[str] = []
        first, end = self._window(register, options, 90)
        by_partner = options.changed == "partner"
        source = register.partner_changes if by_partner else register.auditor_changes
        old_ids = _firm_ids(register, options.old_firm, notes) if options.old_firm else None
        new_ids = _firm_ids(register, options.new_firm, notes) if options.new_firm else None
        kinds: Counter[Kind] = Counter()
        elsewhere: list[_Form] = []
        hits: list[_Change] = []
        for change in source:
            if not first <= change.new.first_filed <= end:
                continue
            if old_ids is not None and change.old.firm not in old_ids:
                continue
            if new_ids is not None and change.new.firm not in new_ids:
                continue
            # A search for clients that left a firm is about the office they left.
            form = change.old if options.old_firm and not options.new_firm else change.new
            if not _in_office(form, options):
                elsewhere += [form] if _of_kind(change.new.kind, options) else []
            elif not _of_kind(change.new.kind, options):
                kinds[change.new.kind] += 1
            else:
                hits.append(change)
        hits.sort(key=lambda hit: (hit.new.first_filed, int(hit.new["form_id"])), reverse=True)
        rows: list[Facts] = []
        items: list[Primitive] = []
        for change in hits[options.offset : options.offset + options.limit]:
            facts = self._change(register, change, by_partner)
            rows.append(facts)
            old, new = change.old, change.new
            what = (
                f"new audit partner at {_tidy(new['firm'])}"
                if by_partner
                else f"auditor changed from {_tidy(old['firm'])} to {_tidy(new['firm'])}"
            )
            name = str(facts["company"])
            items.append(self._filing(name, new, facts, f"{name}, {what}"))
        window = self._window_notes(register, first, end)
        if not hits and "The file has no forms from these dates." not in window:
            notes.append(
                f"No {options.changed} change among {_KIND_NAMES[options.issuer_type]} fits "
                f"between {first} and {end}."
            )
            if elsewhere and _place(options):
                named = bool(options.old_firm or options.new_firm)
                notes.append(_office_note(elsewhere, options, named))
        notes += window
        for kind, number in kinds.items():
            notes.append(_more(number, kind))
        notes.append(_CHANGE_NOTE)
        return self._reply(
            register,
            "changes",
            rows,
            items,
            len(hits),
            options.offset,
            notes,
            {"changed": options.changed, "filed_from": first, "filed_to": end},
        )

    @staticmethod
    def _change(register: _Register, change: _Change, by_partner: bool) -> Facts:
        old, new = change.old, change.new
        facts = _identity(change.issuer, new)
        facts |= {
            "change_filed": new.first_filed,
            "old_firm": _tidy(old["firm"]),
            "new_firm": _tidy(new["firm"]),
            "old_partner": _person(old),
            "new_partner": _person(new),
        }
        if not by_partner:
            same = register.moves[old.firm, new.firm]
            facts["issuers_with_same_move"] = same
            labels = []
            if _alike(register, change):
                labels.append(
                    "The two firm names start alike. They can belong to one network, or be the "
                    "same firm under a new ID."
                )
            if same >= _MANY_MOVES and register.active[old.firm] < same / 2:
                labels.append(
                    f"{same:,} issuers made this move and the old firm has few clients left. It "
                    "may have joined the new firm, or closed."
                )
            if labels:
                facts["move_label"] = " ".join(labels)
            if any(one.firm == new.firm and one.period < old.period for one in change.issuer.forms):
                facts["return_label"] = "The new firm had audited this issuer before."
        if not {*_words(old["issuer"])} & {*_words(new["issuer"])}:
            facts["name_label"] = (
                "The two forms name the company differently. It may have a new name, or the forms "
                "may cover two companies that merged."
            )
        facts["last_audit_before"] = _brief(old)
        facts["first_audit_after"] = _audit(new)
        if change.issuer.last.firm != new.firm:
            facts["auditor_now"] = _tidy(change.issuer.last["firm"])
        return facts

    def _firms(self, register: _Register, options: FirmRank) -> AdapterResult:
        notes: list[str] = []
        first, end = self._window(register, options, 365)
        ids = _firm_ids(register, options.firm, notes) if options.firm else None
        won: dict[str, Counter[str]] = defaultdict(Counter)
        lost: dict[str, Counter[str]] = defaultdict(Counter)
        for change in register.auditor_changes:
            old, new = change.old, change.new
            if not first <= new.first_filed <= end or not _of_kind(new.kind, options):
                continue
            if _in_office(new, options):
                won[new.firm][old.firm] += 1
            if _in_office(old, options):
                lost[old.firm][new.firm] += 1
        clients: Counter[str] = Counter()
        fresh: Counter[str] = Counter()
        for issuer in register.issuers.values():
            for form in issuer.clients(issuer.parts[-1]):
                if (
                    form.report >= register.current_from
                    and _of_kind(form.kind, options)
                    and _in_office(form, options)
                ):
                    clients[form.firm] += 1
            start = min(issuer.forms, key=lambda form: form.first_filed)
            if (
                first <= start.first_filed <= end
                and _of_kind(start.kind, options)
                and _in_office(start, options)
            ):
                fresh[start.firm] += 1
        table: list[tuple[str, int, int]] = [
            (number, won[number].total(), lost[number].total())
            for number in {*won, *lost, *clients, *fresh}
            if ids is None or number in ids
        ]
        order: dict[str, Callable[[tuple[str, int, int]], int]] = {
            "net_gained": lambda row: row[2] - row[1],
            "net_lost": lambda row: row[1] - row[2],
            "gained": lambda row: -row[1],
            "lost": lambda row: -row[2],
            "clients": lambda row: -clients[row[0]],
        }
        table.sort(key=lambda row: (order[options.sort](row), -clients[row[0]], int(row[0])))

        def named(count: Counter[str]) -> list[JsonValue]:
            return [
                {"firm": register.firms[number].name, "firm_id": number, "clients": moved}
                for number, moved in count.most_common(5)
            ]

        rows: list[Facts] = []
        items: list[Primitive] = []
        for number, gained, gone in table[options.offset : options.offset + options.limit]:
            firm = register.firms[number]
            facts: Facts = {
                "firm": firm.name,
                "firm_id": number,
                "firm_country": firm.country,
                "other_names": [name for name in firm.names if name != firm.name],
                "clients_now": clients[number],
                "gained": gained,
                "lost": gone,
                "net": gained - gone,
                "first_time_clients": fresh[number],
                "gained_from": named(won[number]),
                "lost_to": named(lost[number]),
            }
            rows.append(_filled(facts))
            items.append(
                Organization(
                    id=f"{self.provider_id}:firm:{number}",
                    provider=self.provider_id,
                    title=firm.name,
                    summary=f"{clients[number]:,} clients now. {gained:,} came from other firms "
                    f"and {gone:,} left for other firms from {first} to {end}.",
                    name=firm.name,
                    industry="Accounting",
                    location=firm.country,
                    url=_PAGE,
                    identifiers={"pcaob_firm_id": number},
                    attributes=rows[-1],
                )
            )
        if not table and (ids is None or ids):
            notes.append(f"No firm has {_KIND_NAMES[options.issuer_type]} that fit this search.")
        notes += self._window_notes(register, first, end)
        notes.append(
            "gained and lost count clients that moved between two firms, by the filing date of the "
            "first form of the new firm. With a place set, gained goes by the office of the new "
            "firm and lost by the office the client left. clients_now is as of the end of the "
            "file, whatever dates you ask. A client that left the stock market is not in lost. "
            "first_time_clients had no earlier form in the file. When firms merge, all clients of "
            "one move at once."
        )
        return self._reply(
            register,
            "firms",
            rows,
            items,
            len(table),
            options.offset,
            notes,
            {"counts": _KIND_NAMES[options.issuer_type], "filed_from": first, "filed_to": end},
        )


def _partner_test(typed: str) -> Callable[[_Form], bool]:
    """Fits a partner ID, now or before, or a name. The middle name can be left out."""
    if typed.isdecimal():
        number = typed.zfill(10)
        return lambda form: number in (form["partner_id"], *_ids(form["partner_ids"]))
    wanted = _plain(typed)
    return lambda form: (
        _rank(wanted, _plain(_person(form))) is not None
        or "".join(wanted) == "".join(_plain(_person(form, short=True)))
    )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [AuditFirmsAdapter(settings, http)]
