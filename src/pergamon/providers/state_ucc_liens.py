"""UCC liens on companies in Colorado, Oregon, Connecticut and New York City, from open tables.

Each register publishes its filings in another way.

- Colorado keeps filings, debtors, secured parties and collateral in four tables that share
  ``fileid``. Every later filing has its own ``fileid`` and names the first one in
  ``masterdocumentid``.
- Oregon lists the secured party of every current lien, and all parties for last month only.
- Connecticut has one table. The reader of ``connecticut-registry`` reads it here too.
- New York City keeps filings, parties and references between filings in three ACRIS tables.

The portals join no tables, so this reader finds the filings of a name first and then reads the
rest of each lien by its number.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, JsonValue, ValidationError, field_validator, model_validator

from pergamon.company_names import ENDINGS, MATCHES, SAME_WORD, NameMatch, WantedName, name_words
from pergamon.company_names import sql_text as _quote
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, PergamonError, UpstreamError
from pergamon.http import HttpGateway, note_errors, note_unread
from pergamon.primitives import Filing
from pergamon.providers.base import SourceAdapter
from pergamon.providers.connecticut_registry import LIENS as _CT_LIENS
from pergamon.providers.connecticut_registry import (
    ConnecticutRegistryAdapter,
    LienSearch,
    lien_facts,
    read_portal,
)
from pergamon.providers.utils import as_list, as_object, optional_object

_HOSTS = {
    "CO": "data.colorado.gov",
    "OR": "data.oregon.gov",
    "CT": "data.ct.gov",
    "NY": "data.cityofnewyork.us",
}
_OFFICES = {
    "CO": "Colorado Secretary of State",
    "OR": "Oregon Secretary of State",
    "CT": "Connecticut Secretary of the State",
    "NY": "New York City Department of Finance, ACRIS",
}
_CO_FILINGS = "wffy-3uut"
_CO_DEBTORS = "8upq-58vz"
_CO_SECURED = "ap62-sav4"
_CO_COLLATERAL = "4am6-w6u4"
_OR_FILINGS = "snfi-f79b"
_OR_SECURED = "2kf7-i54h"
_NY_FILINGS = "sv7x-dduq"
_NY_PARTIES = "nbbg-wtuz"
_NY_REFERENCES = "6y3e-jcrc"

# A portal answers at most this many rows, and this many numbers fit in one address.
_MAX_ROWS = 50_000
_NUMBERS_AT_ONCE = 400
# A big lender has tens of thousands of filings. The newest of them are read in full.
_POOL = 800
_MAX_MERGED = 200
_MAX_COLLATERAL = 600
_CACHE_SECONDS = 21_600

# ACRIS codes of filings, from the city's table of document codes. The first ones start a lien.
_NY_FIRST = {
    "INIT": "UCC financing statement",
    "INIC": "UCC financing statement on a co-op",
    "UCC1": "UCC financing statement",
    "FL": "Federal tax lien",
    "FTL": "Other federal lien",
    "NTXL": "Estate tax lien",
}
_NY_LATER = {
    "AMFL": "Amendment of a federal lien",
    "AMND": "UCC amendment",
    "ASGN": "UCC assignment",
    "ASUM": "UCC assumption",
    "BRUP": "UCC bankruptcy notice",
    "CNFL": "Continuation of a federal lien",
    "CONT": "UCC continuation",
    "CORP": "UCC correction statement",
    "DPFTL": "Discharge of property from a federal lien",
    "NAFTL": "Certificate that a federal lien does not attach",
    "PRCFL": "Partial revocation of a federal lien release",
    "PRFL": "Partial release of a federal lien",
    "PSGN": "UCC partial assignment",
    "PWFL": "Partial withdrawal of a federal lien",
    "RCRFL": "Revocation of a federal lien release",
    "RFL": "Release of a federal lien",
    "RFTL": "Release of a federal lien",
    "RLSE": "UCC release or amendment",
    "SUBO": "UCC subordination",
    "TERM": "UCC termination",
    "UCC ADEN": "UCC addendum for a co-op",
    "UCC3": "Later UCC filing",
    "WFL": "Withdrawal of a federal lien",
}
_NY_ENDINGS = {"TERM": "termination", "RFL": "release", "RFTL": "release", "WFL": "withdrawal"}
_NY_COLLATERAL = {
    "A": "Co-op with addendum",
    "C": "Co-op",
    "D": "Property of a transmitting utility",
    "F": "Fixtures",
    "M": "Manufactured home",
    "O": "Other",
    "P": "Public finance",
    "R": "Crops, minerals or timber",
}
_NY_CITY = frozenset(("NY", "NYC", "NEW YORK", "NEW YORK CITY", "MANHATTAN"))

UccState = Literal["CO", "OR", "CT", "NY"]
_STATE_ALIASES: dict[str, UccState] = {
    "COLORADO": "CO",
    "OREGON": "OR",
    "CONNECTICUT": "CT",
    "NYC": "NY",
    "NEW YORK": "NY",
    "NEW YORK CITY": "NY",
}
_ALL_STATES: tuple[UccState, ...] = ("CO", "OR", "CT", "NY")

# The city marks no debtor as a person. These words tell a company.
_COMPANY_WORDS = (ENDINGS - {"JR", "SR"} | SAME_WORD.keys()) | frozenset(
    "APARTMENTS APTS AVE AVENUE BAKERY BANK BAR CAFE CAPITAL CHURCH CITY CLEANERS CLUB COMMUNITY "
    "CONDOMINIUM CORPS CREDIT DELI DELICATESSEN DENTAL DESIGN DINER ESTATES FARMS FOOD FOODS FUND "
    "FURNITURE GALLERY GARAGE GROCERY HOLDING HOLDINGS HOTEL HOUSE HOUSING INVESTORS LABORATORIES "
    "LAUNDROMAT LEASING MANOR MARKET MEDICAL OWNERS PARTNERS PHARMACY PIZZA PLAZA PRESS PRINTING "
    "REALTY RESTAURANT RESTAURANTS SALON SCHOOL SHOP SOCIETY SOLUTIONS SPA STATION STORE STORES "
    "STREET STUDIO STUDIOS SUPERMARKET TENANTS THEATRE TOWER TOWERS TRADING TRUST USA VENTURES "
    "WAREHOUSE WINES".split()
)

_NOTE = (
    "Each entry is one lien with its later filings. A lender listed there can have sold the loan. "
    "Companies that owe money are listed. Private persons are left out. An empty answer does not "
    "prove that a company has no debt, because a lien is filed in the state where the company was "
    "formed and most states publish no open table. No register gives the loan amount. A name is a "
    "candidate and no proof, so check the address."
)

Row = Mapping[str, JsonValue]
Facts = dict[str, JsonValue]


def _text(row: Row, column: str) -> str:
    """The published text, or nothing where the table has a filler."""
    value = row.get(column)
    text = " ".join(str(value).split()) if value is not None else ""
    if re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+", text):
        text = text[:10]
    return "" if text in ("0001-01-01", "9999-12-31") else text


def _in(column: str, values: Iterable[str]) -> str:
    return f"{column} in ({','.join(map(_quote, values))})"


def _between(column: str, options: StateUccSearchInput) -> list[str]:
    first, last = options.filed_from, options.filed_to
    out = [f"{column} >= '{first.isoformat()}'"] if first else []
    return [*out, f"{column} <= '{last.isoformat()}T23:59:59'"] if last else out


def _and(parts: Iterable[str]) -> str:
    return " and ".join(part for part in parts if part)


def _unique(values: Iterable[str]) -> list[str]:
    return [value for value in dict.fromkeys(values) if value]


def _parts(numbers: Sequence[str]) -> list[Sequence[str]]:
    return [
        numbers[start : start + _NUMBERS_AT_ONCE]
        for start in range(0, len(numbers), _NUMBERS_AT_ONCE)
    ]


def _filled(facts: Mapping[str, object]) -> Facts:
    return cast(Facts, {key: value for key, value in facts.items() if value not in (None, "", [])})


def _is_person(name: str, *, broad: bool) -> bool:
    """Whether ACRIS names a private person, as in DOE, JANE.

    A broad search also leaves out a name that nothing marks as a company.
    """
    words = name_words(name)
    if any(word in _COMPANY_WORDS or re.search(r"\d", word) for word in words):
        return False
    return "," in name or broad


def _link(state: UccState, table: str, column: str, value: str) -> str:
    """A link that opens the published rows behind one lien."""
    return f"https://{_HOSTS[state]}/resource/{table}.json?{column}={value}"


def _lapse_label(ended: str, lapse: str, missing: str) -> str:
    if ended:
        return f"{ended} The lien has probably ended."
    if not lapse:
        return missing
    past = lapse < datetime.now(UTC).date().isoformat()
    return "This lien is past its lapse date." if past else ""


class StateUccSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: UccState | None = Field(
        default=None,
        description=(
            "CO, OR, CT or NY. NY covers New York City without Staten Island. Leave it out to ask "
            "all four. No other state is covered."
        ),
    )
    debtor: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Name of the company that borrowed or owes tax. Oregon names debtors only for last "
            "month's filings."
        ),
    )
    secured_party: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Name of the lender, lessor or tax office, such as Kubota Credit.",
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "City of the debtor or of the secured party. Connecticut compares the debtor's town."
        ),
    )
    file_number: str | None = Field(
        default=None,
        min_length=3,
        max_length=40,
        description="Number of a filing. It also finds the lien of a later filing.",
    )
    filed_from: date | None = Field(
        default=None, description="Lien first filed on or after this date."
    )
    filed_to: date | None = Field(
        default=None, description="Lien first filed on or before this date."
    )
    limit: int = Field(default=20, ge=1, le=100, description="Liens to return.")
    offset: int = Field(
        default=0,
        ge=0,
        le=10_000,
        description=(
            f"Liens to skip, for paging. Without state, offset and limit together reach the first "
            f"{_MAX_MERGED} liens. Set state to page further."
        ),
    )

    @field_validator("state", mode="before")
    @classmethod
    def _normalize_state(cls, value: object) -> object:
        if isinstance(value, str):
            key = " ".join(value.upper().split())
            return _STATE_ALIASES.get(key, key)
        return value

    @field_validator("debtor", "secured_party")
    @classmethod
    def _some_letters(cls, value: str | None) -> str | None:
        if value is not None and not name_words(value):
            raise ValueError("Use at least one letter or number of the name")
        return value

    @model_validator(mode="after")
    def _validate_query(self) -> StateUccSearchInput:
        if self.filed_from and self.filed_to and self.filed_from > self.filed_to:
            raise ValueError("filed_from cannot be after filed_to")
        if not any((self.debtor, self.secured_party, self.file_number, self.city, self.filed_from)):
            raise ValueError(
                "Provide at least one filter: debtor, secured_party, file_number, city, "
                "or filed_from"
            )
        if self.state is None and self.offset + self.limit > _MAX_MERGED:
            raise ValueError(f"Set state to page past the first {_MAX_MERGED} liens")
        return self


@dataclass(slots=True)
class _Lien:
    """What a search needs to know of one lien before the rest of it is read."""

    number: str
    filed: str
    debtors: list[Row] = field(default_factory=list)
    secured: list[Row] = field(default_factory=list)
    filings: list[Row] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Found:
    """The first liens of one register in order. ``total`` is None when more was left unread."""

    records: list[Facts]
    total: int | None
    coverage: str
    tables: tuple[str, ...]
    unread: Mapping[str, str] = field(default_factory=dict)  # What did not come, and why.


class _Wanted:
    """The tests that every register applies in the same way."""

    def __init__(self, options: StateUccSearchInput) -> None:
        self.options = options
        self.debtor = WantedName(options.debtor) if options.debtor else None
        self.secured = WantedName(options.secured_party) if options.secured_party else None
        self.city = " ".join(options.city.upper().split()) if options.city else None
        self.need = options.offset + options.limit
        # A search without a name or a number would also list private persons.
        self.broad = not (options.debtor or options.file_number)

    def in_time(self, filed: str) -> bool:
        first, last = self.options.filed_from, self.options.filed_to
        if not (first or last):
            return True
        return bool(filed) and not (
            (first and filed < first.isoformat()) or (last and filed > last.isoformat())
        )

    def in_city(self, cities: Iterable[str]) -> bool:
        if not self.city:
            return True
        wanted = _NY_CITY if self.city in _NY_CITY else {self.city}
        return any(city.upper() in wanted for city in cities)

    def rank(self, names: Iterable[str]) -> int | None:
        """How near the nearest debtor is, or None when none fits."""
        if not self.debtor:
            return 0
        ranks = [rank for name in names if (rank := self.debtor.rank(name)) is not None]
        return min(ranks, default=None)

    def lent(self, names: Iterable[str]) -> bool:
        return not self.secured or any(self.secured.rank(name) is not None for name in names)

    def in_order(self, liens: Iterable[tuple[int, _Lien]]) -> list[_Lien]:
        """The nearest debtor name first, and the newest among equals."""
        newest = sorted(liens, key=lambda one: (one[1].filed, one[1].number), reverse=True)
        return [lien for _, lien in sorted(newest, key=lambda one: one[0])]


def _cut_note(cut: bool) -> str:
    return (
        f" More filings fit than were read, so there is no total. The {_POOL} nearest or newest "
        "were read. Add a debtor, a secured party, a city or dates to see others."
        if cut
        else ""
    )


class StateUccLiensAdapter(SourceAdapter):
    provider_id = "state-ucc-liens"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._token = settings.socrata_app_token
        self._connecticut = ConnecticutRegistryAdapter(settings, http)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="UCC Liens in Colorado, Oregon, Connecticut and New York City",
            description=(
                "UCC financing statements on equipment and business assets, with debtor, secured "
                "party and, in Colorado, the collateral. For Connecticut alone, "
                "connecticut-registry liens.search also filters by industry, kind of lender, lien "
                "type and lapse date."
            ),
            homepage=f"https://{_HOSTS['CO']}/d/{_CO_FILINGS}",
            license=(
                "Public records of the Colorado, Oregon, and Connecticut Secretaries of State "
                "and the New York City Department of Finance."
            ),
            attribution="; ".join(_OFFICES.values()),
            capabilities=(
                CapabilityDescriptor(
                    id="filings.search",
                    summary=(
                        "Which lenders and tax offices have a UCC or tax lien on this company, and "
                        "which companies borrowed from this lender? Covers Colorado, Oregon, "
                        "Connecticut and New York City."
                    ),
                    input_model=StateUccSearchInput,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"filings.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "filings.search" and isinstance(options, StateUccSearchInput):
            return await self._search(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _rows(self, state: UccState, table: str, soql: str, *holds: str) -> list[Row]:
        """Run one query. The columns in ``holds`` have a value in every row of the table."""
        result = await read_portal(
            self._http,
            _HOSTS[state],
            table,
            soql,
            token=self._token,
            provider=self.provider_id,
        )
        reply = await asyncio.to_thread(result.json)
        rows: list[Row] = [as_object(row) for row in as_list(reply)]
        if any(not _text(row, column) for row in rows for column in holds):
            raise UpstreamError(
                f"{_HOSTS[state]} sent rows without {' or '.join(holds)}, so this is not evidence "
                "that nothing fits"
            )
        return rows

    async def _of(
        self, state: UccState, table: str, column: str, values: Iterable[str], *holds: str
    ) -> list[Row]:
        """Every row that has one of these numbers."""
        numbers = _unique(values)
        parts = await asyncio.gather(
            *(
                self._rows(
                    state,
                    table,
                    f"select * where {_in(column, part)} order by :id limit {_MAX_ROWS}",
                    *(holds or (column,)),
                )
                for part in _parts(numbers)
            )
        )
        return [row for part in parts for row in part]

    @staticmethod
    async def _extra(
        unread: dict[str, str], what: str, call: Awaitable[list[Row] | None]
    ) -> list[Row]:
        """Rows that only add to liens already found. The liens stay when these do not come."""
        try:
            return await call or []
        except PergamonError as exc:
            unread[what] = exc.message
            note_unread()
            return []

    # Colorado

    async def _co_parties(
        self, table: str, name: WantedName | None, city: str | None
    ) -> tuple[dict[str, int], bool]:
        """The filings that name a party, with the rank of the name, and whether some are missing.

        A debtor whose name was changed or deleted later is marked inactive.
        """
        rows = await self._rows(
            "CO",
            table,
            "select fileid,organizationname where "
            + _and(
                (
                    "recordstatus = 'active' and organizationname is not null",
                    name.sql("organizationname") if name else "",
                    f"upper(city) = {_quote(city)}" if city else "",
                )
            )
            + f" order by fileid desc limit {_MAX_ROWS}",
            "fileid",
            "organizationname",
        )
        found: dict[str, int] = {}
        for row in rows:
            rank = name.rank(_text(row, "organizationname")) if name else 0
            if rank is not None:
                number = _text(row, "fileid")
                found[number] = min(rank, found.get(number, rank))
        return found, len(rows) == _MAX_ROWS

    async def _co_candidates(self, wanted: _Wanted) -> tuple[list[str], bool]:
        """Numbers of filings that can fit, and whether more could."""
        options, near = wanted.options, dict[str, int]()
        if options.file_number:
            number = _quote(options.file_number.upper())
            tests = [f"transactionid = {number}", f"masterdocumentid = {number}"]
            if options.file_number.isdecimal():
                tests.append(f"fileid = {number}")
            rows = await self._rows(
                "CO",
                _CO_FILINGS,
                f"select fileid where {' or '.join(tests)} order by fileid limit {_MAX_ROWS}",
                "fileid",
            )
            return [_text(row, "fileid") for row in rows][:_POOL], len(rows) > _POOL
        cut = False
        if wanted.debtor:
            near, cut = await self._co_parties(_CO_DEBTORS, wanted.debtor, None)
        elif wanted.secured:
            near, cut = await self._co_parties(_CO_SECURED, wanted.secured, None)
            if wanted.city:
                (borrowers, more), (lenders, _) = await asyncio.gather(
                    self._co_parties(_CO_DEBTORS, None, wanted.city),
                    self._co_parties(_CO_SECURED, wanted.secured, wanted.city),
                )
                near = {number: 0 for number in near if number in borrowers or number in lenders}
                cut = cut or more
        elif wanted.city:
            near, cut = await self._co_parties(_CO_DEBTORS, None, wanted.city)
        dated = options.filed_from or options.filed_to
        if not wanted.debtor and (dated or not near):
            if near or not (wanted.secured or wanted.city):
                rows = await self._rows(
                    "CO",
                    _CO_FILINGS,
                    "select fileid where "
                    + _and(("transactiontype = 'Initial Filing'", *_between("filingdate", options)))
                    + f" order by filingdate desc,fileid desc limit {_MAX_ROWS}",
                    "fileid",
                )
                inside = [_text(row, "fileid") for row in rows]
                cut = cut or len(rows) == _MAX_ROWS
                near = {number: 0 for number in inside if not near or number in near}
        numbers = sorted(near, key=lambda number: (near[number], -int(number)))
        return numbers[:_POOL], cut or len(numbers) > _POOL

    async def _colorado(self, wanted: _Wanted) -> _Found:
        numbers, cut = await self._co_candidates(wanted)
        matched = await self._of("CO", _CO_FILINGS, "fileid", numbers, "fileid", "masterdocumentid")
        filings = await self._of(
            "CO",
            _CO_FILINGS,
            "masterdocumentid",
            (_text(row, "masterdocumentid") for row in matched),
            "fileid",
            "masterdocumentid",
        )
        if numbers and not filings:
            raise UpstreamError("Colorado sent no filings for the names it found")
        liens: dict[str, _Lien] = {}
        lien_of: dict[str, _Lien] = {}
        for row in sorted(
            filings, key=lambda row: (_text(row, "filingdate"), _text(row, "fileid"))
        ):
            number = _text(row, "masterdocumentid")
            lien = liens.setdefault(number, _Lien(number, _text(row, "filingdate")))
            lien.filings.append(row)
            lien_of[_text(row, "fileid")] = lien
        both = bool(wanted.secured or wanted.city)
        for row in await self._of("CO", _CO_DEBTORS, "fileid", lien_of):
            lien_of[_text(row, "fileid")].debtors.append(row)
        for row in await self._of("CO", _CO_SECURED, "fileid", lien_of) if both else ():
            lien_of[_text(row, "fileid")].secured.append(row)
        fits: list[tuple[int, _Lien]] = []
        for lien in liens.values():
            debtors = [row for row in lien.debtors if _text(row, "recordstatus") == "active"]
            names = _unique(_text(row, "organizationname") for row in debtors)
            lenders = [row for row in lien.secured if _text(row, "recordstatus") == "active"]
            rank = wanted.rank(names)
            if (
                rank is not None
                and (names or not wanted.broad)
                and wanted.in_time(lien.filed)
                and wanted.in_city(_text(row, "city") for row in (*debtors, *lenders))
                and wanted.lent(_text(row, "organizationname") for row in lenders)
            ):
                fits.append((rank, lien))
        page = wanted.in_order(fits)[: wanted.need]
        files = [_text(row, "fileid") for lien in page for row in lien.filings]
        unread: dict[str, str] = {}
        if not both:
            lenders_of = self._of("CO", _CO_SECURED, "fileid", files)
            for row in await self._extra(unread, "secured parties", lenders_of):
                lien_of[_text(row, "fileid")].secured.append(row)
        collateral: dict[str, list[str]] = {}
        pledged = self._of("CO", _CO_COLLATERAL, "fileid", files)
        for row in await self._extra(unread, "collateral", pledged):
            if _text(row, "recordstatus") == "active":
                parts = (
                    _text(row, "collateraldescription"),
                    _text(row, "additionalcollateraldescription"),
                )
                told = ". ".join(part for part in parts if part and part.upper() != "UNKNOWN")
                collateral.setdefault(lien_of[_text(row, "fileid")].number, []).append(told)
        return _Found(
            [_colorado_record(lien, collateral.get(lien.number, [])) for lien in page],
            None if cut else len(fits),
            "UCC filings, federal tax liens and state liens since the 1960s, updated daily."
            + _cut_note(cut),
            (_CO_FILINGS, _CO_DEBTORS, _CO_SECURED, _CO_COLLATERAL),
            unread,
        )

    # Oregon

    async def _oregon(self, wanted: _Wanted) -> _Found:
        """Read last month's filings whole, and the current liens of a lender or a number."""
        options = wanted.options
        recent = await self._rows(
            "OR",
            _OR_FILINGS,
            "select lien_type,original_file_number,file_number,file_type,filing_date,lapse_date,"
            "party_type,entity_type,entity,mail_addr_1,city_descr,st_cd_txt,zip_code_txt,image_link"
            f" order by :id limit {_MAX_ROWS}",
            "original_file_number",
            "file_number",
            "party_type",
        )
        if not recent:
            raise UpstreamError("Oregon sent an empty table of last month's filings")
        months = [_text(row, "filing_date") for row in recent]
        liens: dict[str, _Lien] = {}
        for row in recent:
            number = _text(row, "original_file_number")
            first = _text(row, "filing_date") if _text(row, "file_type") == "INITIAL" else ""
            lien = liens.setdefault(number, _Lien(number, first))
            lien.filed = lien.filed or first
            lien.filings.append(row)
            side = lien.debtors if _text(row, "party_type") == "DB" else lien.secured
            side.append(row)
        rows: list[Row] = []
        unread: dict[str, str] = {}
        cut = False
        if not wanted.debtor and not (wanted.city and not wanted.secured):
            number = (options.file_number or "").upper()
            rows = await self._rows(
                "OR",
                _OR_SECURED,
                "select * where "
                + (
                    _and(
                        (
                            wanted.secured.sql("secured_party") if wanted.secured else "",
                            f"(filenumber = {_quote(number)} or filenumber like "
                            f"{_quote(number.partition('-')[0] + '-%')})"
                            if number
                            else "",
                            *_between("filing_date", options),
                        )
                    )
                )
                + f" order by filing_date desc,filenumber desc limit {_MAX_ROWS}",
                "filenumber",
            )
            cut = len(rows) == _MAX_ROWS
        else:
            later = [number for number, lien in liens.items() if not lien.filed]
            older = self._of("OR", _OR_SECURED, "filenumber", later)
            if options.filed_from or options.filed_to or wanted.secured or options.file_number:
                rows = await older  # These filters cannot be decided without them.
            else:
                rows = await self._extra(unread, "first filings of older liens", older)
        for row in rows:
            number = _text(row, "filenumber").partition("-")[0]
            lien = liens.setdefault(number, _Lien(number, ""))
            if "-" not in _text(row, "filenumber"):
                lien.filed = lien.filed or _text(row, "filing_date")
            lien.secured.append(row)
        fits: list[tuple[int, _Lien]] = []
        for lien in liens.values():
            names = _oregon_debtors(lien)
            lenders = _oregon_lenders(lien)
            rank = wanted.rank(names)
            persons = bool(lien.debtors) and not names
            if options.file_number:
                asked = options.file_number.upper()
                numbers = {lien.number, *(_text(row, "file_number") for row in lien.filings)}
                numbers |= {_text(row, "filenumber") for row in lien.secured}
                if asked not in numbers:
                    continue
            parties = (*lien.debtors, *lien.secured)
            if (
                rank is not None
                and not (persons and wanted.broad)
                and wanted.in_time(lien.filed)
                and wanted.lent(lenders)
                and wanted.in_city(
                    _text(row, "city_descr") or _text(row, "city") for row in parties
                )
            ):
                fits.append((rank, lien))
        coverage = (
            f"Debtors only for filings of {min(months)} to {max(months)}, because Oregon publishes "
            "no older ones. The lender is known for every current lien, updated monthly."
        )
        if wanted.debtor:
            coverage += " So an empty answer says nothing about older liens on this company."
        if cut:
            coverage += f" Only the newest {_MAX_ROWS:,} rows were read."
        return _Found(
            [
                _oregon_record(lien, whole=not unread)
                for lien in wanted.in_order(fits)[: wanted.need]
            ],
            None if cut else len(fits),
            coverage,
            (_OR_FILINGS, _OR_SECURED),
            unread,
        )

    # Connecticut

    async def _connecticut_liens(self, wanted: _Wanted) -> _Found:
        options = wanted.options
        coverage = (
            "Liens that are open or lapsed less than a year ago, with tax liens, updated daily."
        )
        try:
            search = LienSearch(
                debtor=options.debtor,
                secured_party=options.secured_party,
                lien_number=options.file_number,
                town=options.city,
                filed_from=options.filed_from,
                filed_to=options.filed_to,
            )
        except ValidationError as exc:
            if options.state == "CT":
                raise InvalidOptions(str(exc.errors()[0]["msg"])) from exc
            return _Found(
                [], 0, "Not searched, because this number or town is not one of theirs.", ()
            )
        found = await self._connecticut.find_liens(search.model_copy(update={"limit": wanted.need}))
        today = datetime.now(UTC).date().isoformat()
        if found.total is None:
            coverage += " More filings fit than were read, so there is no total."
        return _Found(
            [_connecticut_record(rows, lien_facts(rows, today)) for rows in found.liens],
            found.total,
            coverage,
            (_CT_LIENS,),
        )

    # New York City

    async def _ny_parties(self, name: WantedName, *sides: str) -> tuple[dict[str, int], bool]:
        rows = await self._rows(
            "NY",
            _NY_PARTIES,
            f"select document_id,name where {_in('party_type', sides)} and {name.sql('name')} "
            f"order by document_id desc limit {_MAX_ROWS}",
            "document_id",
            "name",
        )
        found: dict[str, int] = {}
        for row in rows:
            written, number = _text(row, "name"), _text(row, "document_id")
            rank = name.rank(written)
            if rank is None or (sides == ("1",) and _is_person(written, broad=False)):
                continue
            found[number] = min(rank, found.get(number, rank))
        return found, len(rows) == _MAX_ROWS

    async def _ny_candidates(self, wanted: _Wanted) -> tuple[list[str], bool]:
        options = wanted.options
        if options.file_number:
            number = _quote(options.file_number.upper())
            rows = await self._rows(
                "NY",
                _NY_FILINGS,
                f"select document_id where document_id = {number} or crfn = {number} or "
                f"file_nbr = {number} order by document_id limit {_MAX_ROWS}",
                "document_id",
            )
            return [_text(row, "document_id") for row in rows][:_POOL], len(rows) > _POOL
        near, cut = dict[str, int](), False
        if wanted.debtor:
            near, cut = await self._ny_parties(wanted.debtor, "1")
        elif wanted.secured:
            near, cut = await self._ny_parties(wanted.secured, "2", "3")
        dated = bool(options.filed_from or options.filed_to)
        if not wanted.debtor and not (wanted.secured and not near):
            if dated or not near or len(near) > _POOL:
                # Loans on a co-op are left out. Nearly all of them are on private persons.
                kinds = [kind for kind in _NY_FIRST if kind != "INIC"]
                rows = await self._rows(
                    "NY",
                    _NY_FILINGS,
                    "select document_id where "
                    + _and(
                        (
                            _in("doc_type", kinds),
                            "(ucc_collateral is null or ucc_collateral not in ('A','C'))",
                            *_between("recorded_datetime", options),
                        )
                    )
                    + f" order by recorded_datetime desc,document_id desc limit {_MAX_ROWS}",
                    "document_id",
                )
                inside = [_text(row, "document_id") for row in rows]
                cut = cut or not dated or len(rows) == _MAX_ROWS
                chosen = [number for number in inside if not near or number in near]
                return chosen[:_POOL], cut or len(chosen) > _POOL
        # A number starts with the day of the filing, and with FT before 2003.
        newest = sorted(near, key=lambda number: (number[:2] != "FT", number), reverse=True)
        numbers = sorted(newest, key=near.__getitem__)
        return numbers[:_POOL], cut or len(numbers) > _POOL

    async def _new_york(self, wanted: _Wanted) -> _Found:
        numbers, cut = await self._ny_candidates(wanted)
        filings = {
            _text(row, "document_id"): row
            for row in await self._of("NY", _NY_FILINGS, "document_id", numbers)
        }
        if numbers and not filings:
            raise UpstreamError("New York City sent no filings for the names it found")
        liens = await self._ny_first_filings(filings)
        for row in await self._of("NY", _NY_PARTIES, "document_id", liens):
            lien = liens[_text(row, "document_id")]
            (lien.debtors if _text(row, "party_type") == "1" else lien.secured).append(row)
        later_read = bool(wanted.debtor and wanted.secured)
        if later_read:
            await self._ny_later_filings(liens, filings)
        fits: list[tuple[int, _Lien]] = []
        for lien in liens.values():
            names = _ny_debtors(lien, broad=wanted.broad)
            rank = wanted.rank(names)
            parties = (*lien.debtors, *lien.secured)
            if (
                rank is not None
                and (names or not wanted.broad)
                and wanted.in_time(lien.filed)
                and wanted.in_city(_text(row, "city") for row in parties)
                and (not wanted.debtor or wanted.lent(_text(row, "name") for row in lien.secured))
            ):
                fits.append((rank, lien))
        page = wanted.in_order(fits)[: wanted.need]
        unread: dict[str, str] = {}
        if not later_read:
            more = self._ny_later_filings({lien.number: lien for lien in page}, filings)
            await self._extra(unread, "later filings, such as terminations", more)
        coverage = (
            "Fixture filings, loans on co-ops and federal liens recorded with the city, updated "
            "monthly, without Staten Island and without lapse dates. Liens on the other property "
            "of a company are filed with New York State and are not here."
        )
        if wanted.broad:
            coverage += " Names that do not look like a company are left out."
        return _Found(
            [_ny_record(lien, broad=wanted.broad) for lien in page],
            None if cut else len(fits),
            coverage + _cut_note(cut),
            (_NY_FILINGS, _NY_PARTIES, _NY_REFERENCES),
            unread,
        )

    async def _ny_first_filings(self, filings: dict[str, Row]) -> dict[str, _Lien]:
        """The liens of these filings. A later filing refers to the first one by some number."""
        first = {
            number: row for number, row in filings.items() if _text(row, "doc_type") in _NY_FIRST
        }
        later = [number for number in filings if number not in first]
        references = await self._of("NY", _NY_REFERENCES, "document_id", later)
        found: dict[tuple[str, str], Row] = {}
        for own, theirs in (("document_id", "doc_id_ref"), ("crfn", "crfn"), ("file_nbr",) * 2):
            numbers = [_text(row, theirs) for row in references]
            for row in await self._of("NY", _NY_FILINGS, own, numbers, "document_id"):
                if _text(row, "doc_type") in _NY_FIRST:
                    found[own, _text(row, own)] = row
        tied: set[str] = set()
        for row in references:
            keys = (
                ("document_id", _text(row, "doc_id_ref")),
                ("crfn", _text(row, "crfn")),
                ("file_nbr", _text(row, "file_nbr")),
            )
            for key in keys:
                if key in found:
                    first[_text(found[key], "document_id")] = found[key]
                    tied.add(_text(row, "document_id"))
        # A later filing whose first one is not in the tables stands for itself.
        first |= {number: filings[number] for number in later if number not in tied}
        return {
            number: _Lien(number, _text(row, "recorded_datetime"), filings=[row])
            for number, row in first.items()
        }

    async def _ny_later_filings(self, liens: dict[str, _Lien], filings: Mapping[str, Row]) -> None:
        """Add the later filings that refer to these liens, and the parties they name."""
        lien_of = {
            (column, value): lien
            for lien in liens.values()
            for column, own in (
                ("doc_id_ref", "document_id"),
                ("crfn", "crfn"),
                ("file_nbr", "file_nbr"),
            )
            if (value := _text(lien.filings[0], own))
        }
        parts = await asyncio.gather(
            *(
                self._of("NY", _NY_REFERENCES, column, values, "document_id")
                for column in ("doc_id_ref", "crfn", "file_nbr")
                if (values := [value for name, value in lien_of if name == column])
            )
        )
        owners: dict[str, dict[str, _Lien]] = {}
        for row in (row for part in parts for row in part):
            number = _text(row, "document_id")
            for column in ("doc_id_ref", "crfn", "file_nbr"):
                lien = lien_of.get((column, _text(row, column)))
                if lien and lien.number != number:
                    owners.setdefault(number, {})[lien.number] = lien
        rows = [filings[number] for number in owners if number in filings]
        rows += await self._of(
            "NY", _NY_FILINGS, "document_id", (one for one in owners if one not in filings)
        )
        rows.sort(key=lambda row: _text(row, "recorded_datetime"))
        later = [row for row in rows if _text(row, "doc_type") not in _NY_FIRST]
        for row in later:
            for lien in owners[_text(row, "document_id")].values():
                lien.filings.append(row)
        named = [
            _text(row, "document_id") for row in later if _text(row, "doc_type") in ("ASGN", "PSGN")
        ]
        order = {number: place for place, number in enumerate(named)}
        parties = await self._of("NY", _NY_PARTIES, "document_id", named)
        parties.sort(key=lambda row: order.get(_text(row, "document_id"), 0))
        for row in parties:
            if _text(row, "party_type") == "3":
                for lien in owners[_text(row, "document_id")].values():
                    lien.secured.append(row)

    # All registers

    async def _search(self, options: StateUccSearchInput) -> AdapterResult:
        states: tuple[UccState, ...] = (options.state,) if options.state else _ALL_STATES
        wanted = _Wanted(options)
        readers: dict[UccState, Callable[[_Wanted], Coroutine[Any, Any, _Found]]] = {
            "CO": self._colorado,
            "OR": self._oregon,
            "CT": self._connecticut_liens,
            "NY": self._new_york,
        }
        outcomes = await asyncio.gather(
            *(readers[state](wanted) for state in states), return_exceptions=True
        )
        found: dict[UccState, _Found] = {}
        errors: dict[str, str] = {}
        for state, outcome in zip(states, outcomes, strict=True):
            if isinstance(outcome, _Found):
                found[state] = outcome
                continue
            # With no register left there is nothing to answer, so the last failure is raised.
            if not isinstance(outcome, PergamonError) or len(errors) + 1 == len(states):
                raise outcome
            errors[state] = outcome.message
            note_errors([outcome])
        records = [record for one in found.values() for record in one.records]
        for record in records:
            if wanted.debtor:
                names = cast(list[str], record.get("debtors") or [])
                record["name_match"] = wanted.debtor.label(*names)
        records.sort(key=lambda one: str(one.get("filed_date") or ""), reverse=True)
        near = {match: place for place, match in enumerate(MATCHES)}
        records.sort(key=lambda one: near.get(cast(NameMatch, one.get("name_match")), len(near)))
        return self._answer(options, states, found, errors, records)

    def _answer(
        self,
        options: StateUccSearchInput,
        states: Sequence[UccState],
        found: Mapping[UccState, _Found],
        errors: Mapping[str, str],
        records: Sequence[Facts],
    ) -> AdapterResult:
        window = records[options.offset : options.offset + options.limit]
        end = options.offset + len(window)
        totals = [one.total for one in found.values()]
        known = [total for total in totals if total is not None]
        total = sum(known) if len(known) == len(totals) and not errors else None
        # Each register gives as many liens as this page needs, so a full page can have a next one.
        more = bool(window) and (end < total if total is not None else len(window) == options.limit)
        stops = more and options.state is None and end + options.limit > _MAX_MERGED
        note = _NOTE
        if options.debtor and records:
            note = "The nearest debtor name comes first, and the newest among equals. " + note
        if options.filed_from or options.filed_to:
            note = (
                "filed_from and filed_to look at the day a lien was first filed. A later "
                "amendment, renewal or termination on these days does not count. " + note
            )
        if stops:
            note = (
                f"More liens fit. The next page would pass the first {_MAX_MERGED}, which needs a "
                "state. Set state to page further. " + note
            )
        unread: dict[str, str] = {
            state: (
                f"{_OFFICES[state]} did not answer for {', '.join(one.unread)}. What these hold "
                "is unknown and not absent. Ask again. "
                + " ".join(dict.fromkeys(one.unread.values()))
            )
            for state, one in found.items()
            if one.unread
        }
        if unread:
            note = " ".join((*unread.values(), note))
        if errors:
            note = f"{', '.join(errors)} could not be read, so nothing is known there. " + note
        data: Facts = {
            "states_queried": [*states],
            "filings": [*window],
            "count": len(window),
            "total": total,
            "totals_by_state": {state: one.total for state, one in found.items()},
            "coverage": {state: one.coverage for state, one in found.items()},
            "note": note,
        }
        if errors:
            data["state_errors"] = dict(errors)
        if unread:
            data["not_read"] = {**unread}
        return AdapterResult(
            data=data,
            source_urls=[
                f"https://{_HOSTS[state]}/d/{table}"
                for state, one in found.items()
                for table in one.tables
            ],
            page=Page(next_cursor=str(end) if more and not stops else None, total=total),
            primitives=[self._filing(record) for record in window],
            license=(
                "Public records of the Colorado, Oregon, and Connecticut Secretaries of State "
                "and the New York City Department of Finance."
            ),
            attribution="; ".join(_OFFICES[state] for state in found),
            cache_ttl_seconds=0 if errors or unread else _CACHE_SECONDS,
            partial=bool(errors or unread),
        )

    def _filing(self, record: Facts) -> Filing:
        state, number = str(record["state"]), str(record["filing_number"])
        debtor = str(record.get("debtor") or "a debtor that is not named")
        lender = str(record.get("secured_party") or "a secured party that is not named")
        filed = _moment(record.get("filed_date"))
        return Filing(
            id=f"{self.provider_id}:{state}:{number}",
            provider=self.provider_id,
            title=f"Lien on {debtor} held by {lender}",
            summary=" ".join(
                part
                for part in (
                    f"{state} filing {number}.",
                    str(record.get("lapse_label") or ""),
                    f"Lapses {record['lapse_date']}."
                    if record.get("lapse_date") and not record.get("lapse_label")
                    else "",
                )
                if part
            ),
            url=str(record["record_url"]),
            identifiers={"ucc_filing_number": number},
            published_at=filed,
            entity_name=debtor,
            form_type=str(record.get("filing_type_name") or record.get("filing_type") or "UCC"),
            filed_at=filed,
            period_end=_moment(record.get("lapse_date")),
            accession_number=number,
            attributes=record,
        )


def _moment(day: JsonValue) -> datetime | None:
    return datetime.fromisoformat(day).replace(tzinfo=UTC) if isinstance(day, str) else None


_PRIVATE = "A debtor is a private person and is not named here."


def _record(state: UccState, number: str, facts: Mapping[str, object]) -> Facts:
    """The shape that all registers share."""
    debtors = cast(list[str], facts.get("debtors") or [])
    secured = cast(list[str], facts.get("secured_parties") or [])
    return _filled(
        {
            "state": state,
            "jurisdiction": _OFFICES[state],
            "filing_number": number,
            "debtor": debtors[0] if debtors else None,
            "secured_party": secured[0] if secured else None,
            **facts,
        }
    )


def _person_name(row: Row) -> str:
    return " ".join(filter(None, (_text(row, "firstname"), _text(row, "lastname"))))


def _address(row: Row, *columns: str) -> str:
    return ", ".join(filter(None, (_text(row, column) for column in columns)))


def _colorado_record(lien: _Lien, collateral: Sequence[str]) -> Facts:
    first, last = lien.filings[0], lien.filings[-1]
    debtors = [row for row in lien.debtors if _text(row, "recordstatus") == "active"]
    companies = [row for row in debtors if _text(row, "organizationname")]
    active = [row for row in lien.secured if _text(row, "recordstatus") == "active"]
    # A party that passed its claim on stays active and is marked as the assignor.
    holders = [row for row in active if _text(row, "assignor") != "1"] or active
    ends = [row for row in lien.filings if row.get("terminationflag") is True]
    lapse = max(_text(row, "lapsedate") for row in lien.filings)
    ended = f"A termination was filed on {_text(ends[-1], 'filingdate')}." if ends else ""
    company = companies[0] if companies else {}
    told = " | ".join(_unique(collateral))
    return _record(
        "CO",
        lien.number,
        {
            "master_document_id": lien.number,
            "file_id": _text(first, "fileid"),
            "filing_type": _text(first, "documenttype"),
            "transaction_type": _text(first, "transactiontype"),
            "filed_date": lien.filed,
            "filed_label": "The first filing is not in the table. This is the oldest one that is."
            if _text(first, "transactionid") != lien.number
            else None,
            "lapse_date": lapse,
            "terminated": bool(ends),
            "lapse_label": _lapse_label(
                ended, lapse, "The state gives no lapse date. The lien can still be open."
            ),
            "debtors": _unique(_text(row, "organizationname") for row in companies),
            "debtor_label": _PRIVATE if len(companies) < len(debtors) else None,
            "debtor_city": _text(company, "city"),
            "debtor_state": _text(company, "state"),
            "debtor_address": _address(company, "address1", "address2", "city", "state", "zipcode"),
            "secured_parties": _unique(
                _text(row, "organizationname") or _person_name(row) for row in holders
            ),
            "assigned_by": _unique(
                _text(row, "organizationname") for row in active if row not in holders
            ),
            "collateral": told[:_MAX_COLLATERAL],
            "collateral_label": "The description is longer than this."
            if len(told) > _MAX_COLLATERAL
            else None,
            "filings": [
                _filled(
                    {
                        "filing_number": _text(row, "transactionid"),
                        "document": _text(row, "documenttype"),
                        "transaction_type": _text(row, "transactiontype"),
                        "filed": _text(row, "filingdate"),
                    }
                )
                for row in lien.filings
            ],
            "last_filed": _text(last, "filingdate"),
            "record_url": _link("CO", _CO_FILINGS, "masterdocumentid", lien.number),
        },
    )


def _oregon_debtors(lien: _Lien) -> list[str]:
    return _unique(_text(row, "entity") for row in lien.debtors if row.get("entity_type") == "ORG")


def _oregon_lenders(lien: _Lien) -> list[str]:
    return _unique(_text(row, "secured_party") or _text(row, "entity") for row in lien.secured)


def _oregon_record(lien: _Lien, *, whole: bool) -> Facts:
    companies = [row for row in lien.debtors if row.get("entity_type") == "ORG"]
    company = companies[0] if companies else {}
    lender = lien.secured[0] if lien.secured else {}
    rows = [*lien.filings, *lien.secured]
    lapse = max(_text(row, "lapse_date") for row in rows)
    filings = {
        number: _filled(
            {
                "filing_number": number,
                "document": _text(row, "file_type"),
                "transaction_type": _text(row, "file_type"),
                "filed": _text(row, "filing_date"),
            }
        )
        for row in rows
        if (number := _text(row, "file_number") or _text(row, "filenumber"))
    }
    scans = [optional_object(row.get("image_link")) or {} for row in rows]
    if not lien.debtors:
        label = (
            "Oregon names debtors only for last month's filings. record_url opens the state's "
            "entry for this one. The debtor can be a private person."
        )
    else:
        label = _PRIVATE if len(companies) < len(lien.debtors) else ""
    return _record(
        "OR",
        lien.number,
        {
            "original_file_number": lien.number if lien.filings else None,
            "filing_type": _text(rows[0], "lien_type") or _text(rows[0], "lt_cd"),
            "transaction_type": filings.get(lien.number, {}).get("transaction_type"),
            "filed_date": lien.filed,
            "filed_label": ""
            if lien.filed or not whole
            else "Oregon's tables do not hold the first filing.",
            "lapse_date": lapse,
            "lapse_label": _lapse_label("", lapse, "The state gives no lapse date."),
            "debtors": _oregon_debtors(lien),
            "debtor_label": label,
            "debtor_city": _text(company, "city_descr"),
            "debtor_state": _text(company, "st_cd_txt"),
            "debtor_address": _address(
                company, "mail_addr_1", "city_descr", "st_cd_txt", "zip_code_txt"
            ),
            "secured_parties": _oregon_lenders(lien),
            "secured_party_city": _text(lender, "city") or _text(lender, "city_descr"),
            "secured_party_state": _text(lender, "state") or _text(lender, "st_cd_txt"),
            "filings": sorted(filings.values(), key=lambda one: str(one.get("filed"))),
            "record_url": next(
                (link for scan in scans if (link := _text(scan, "url"))),
                f"https://{_HOSTS['OR']}/d/{_OR_SECURED}",
            ),
        },
    )


def _connecticut_record(rows: Sequence[Row], facts: Facts) -> Facts:
    parties = [as_object(party) for party in as_list(facts.get("debtors") or [])]
    companies = [party for party in parties if party.get("party_type") == "organization"]
    lenders = [as_object(party) for party in as_list(facts.get("secured_parties") or [])]
    row = next((row for row in rows if _text(row, "debtor_nm_bus")), {})
    filings = [as_object(filing) for filing in as_list(facts.get("filings") or [])]
    return _record(
        "CT",
        str(facts["lien_number"]),
        {
            "filing_type": facts.get("lien_type_code"),
            "transaction_type": filings[0].get("document") if filings else None,
            "lien_type": facts.get("lien_type"),
            "status": facts.get("status"),
            "filed_date": facts.get("filed"),
            "lapse_date": facts.get("lapses"),
            "lapse_label": facts.get("lapse_label"),
            "debtors": _unique(str(party["name"]) for party in companies),
            "debtor_label": _PRIVATE if len(companies) < len(parties) else None,
            "debtor_city": _text(row, "debtor_ad_city"),
            "debtor_state": _text(row, "debtor_ad_state"),
            "debtor_address": companies[0].get("address") if companies else None,
            "secured_parties": _unique(str(party["name"]) for party in lenders),
            "filings": [
                _filled(
                    {
                        "filing_number": filing.get("filing_number"),
                        "document": filing.get("document"),
                        "transaction_type": filing.get("document"),
                        "filed": filing.get("filed"),
                    }
                )
                for filing in filings
            ],
            "record_url": facts["record_url"],
        },
    )


def _ny_debtors(lien: _Lien, *, broad: bool) -> list[str]:
    names = _unique(_text(row, "name") for row in lien.debtors)
    return [name for name in names if not _is_person(name, broad=broad)]


def _ny_age_label(lien: _Lien) -> str:
    """The city gives no lapse date, so say when a filing is too old to be open without renewal."""
    first = lien.filings[0]
    if _text(first, "doc_type") not in ("INIT", "UCC1") or _text(first, "ucc_collateral") != "F":
        return ""
    renewals = [row for row in lien.filings if _text(row, "doc_type") in ("INIT", "UCC1", "CONT")]
    last = max(_text(row, "recorded_datetime") for row in renewals)
    today = datetime.now(UTC).date()
    if not last or last >= today.replace(year=today.year - 5, day=min(today.day, 28)).isoformat():
        return ""
    return (
        "No filing of the last five years renews this lien. A UCC filing usually lapses after five "
        "years."
    )


def _ny_record(lien: _Lien, *, broad: bool) -> Facts:
    first = lien.filings[0]
    kind = _text(first, "doc_type")
    names = _ny_debtors(lien, broad=broad)
    company: Row = next((row for row in lien.debtors if _text(row, "name") in names), {})
    ends = ""
    for row in lien.filings:
        code, filed = _text(row, "doc_type"), _text(row, "recorded_datetime")
        if code in _NY_ENDINGS:
            ends = f"A {_NY_ENDINGS[code]} was filed on {filed}."
        elif code in ("RCRFL", "PRCFL"):
            ends = ""
    collateral = _text(first, "ucc_collateral")
    return _record(
        "NY",
        _text(first, "crfn") or _text(first, "file_nbr") or lien.number,
        {
            "document_id": lien.number,
            "filing_type": kind,
            "filing_type_code": kind,
            "filing_type_name": (_NY_FIRST | _NY_LATER).get(kind, kind),
            "ucc_collateral_code": collateral,
            "collateral": _NY_COLLATERAL.get(collateral),
            "filed_date": lien.filed,
            "filed_label": "This is a later filing. The city's tables do not tie it to a first one."
            if kind not in _NY_FIRST
            else None,
            "terminated": True if ends else None,
            "lapse_label": _lapse_label(ends, "", _ny_age_label(lien)),
            "debtors": names,
            "debtor_label": _PRIVATE
            if any(_is_person(_text(row, "name"), broad=False) for row in lien.debtors)
            else None,
            "debtor_city": _text(company, "city"),
            "debtor_state": _text(company, "state"),
            "debtor_address": _address(company, "address_1", "address_2", "city", "state", "zip"),
            "secured_parties": _unique(_text(row, "name") for row in lien.secured),
            "filings": [
                _filled(
                    {
                        "filing_number": _text(row, "crfn") or _text(row, "document_id"),
                        "document": (_NY_FIRST | _NY_LATER).get(
                            _text(row, "doc_type"), _text(row, "doc_type")
                        ),
                        "filed": _text(row, "recorded_datetime"),
                    }
                )
                for row in lien.filings
            ],
            "record_url": _link("NY", _NY_FILINGS, "document_id", lien.number),
        },
    )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [StateUccLiensAdapter(settings, http)]
