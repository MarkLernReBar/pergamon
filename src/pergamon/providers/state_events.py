"""Events in the state company registers: mergers, closings, and companies entering or leaving.

New York, Colorado and Connecticut post every filing on their Socrata portals within days.

- New York gives one row to each party of a merger, under one filing number. A second table marks
  the parties that ended in it, so the rest is the company that goes on.
- Colorado writes the other party in a comment, as in ``Merged to SAMPLE LLC``.
- Connecticut lists a merger under one company only. The other party is in the filed paper.

The capability belongs to ``state-company-registers``, which reads the companies behind the filings.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.company_names import WantedName as _Wanted
from pergamon.company_names import core_words as _core
from pergamon.company_names import name_words as _words
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import PergamonError, UpstreamError
from pergamon.http import HttpGateway, note_errors
from pergamon.primitives import Filing, Primitive
from pergamon.providers import connecticut_registry as connecticut
from pergamon.providers.base import SourceAdapter
from pergamon.providers.connecticut_registry import _in, _town_sql
from pergamon.providers.state_companies import (
    _OFFICES,
    ACTIVE,
    CO_HISTORY,
    ENTITIES,
    NY_FILINGS,
    PROVIDER,
    Facts,
    Row,
    StateCompaniesAdapter,
    _at,
    _city_forms,
    _county_forms,
    _filled,
    _moment,
    _name_sql,
    _place,
    _Portals,
    _some_city,
    _some_letters,
    _squeezed_sql,
    _text,
    _unread,
)

CAPABILITY = "events.search"
NY_MERGED = "dnbf-xifz"
_CACHE_SECONDS = 21_600
_MAX_OFFSET = 5_000
# Most events of one state that are checked against the company tables.
_MAX_CHECKED = 6_000
_MAX_ROWS = 20_000
_BATCH = 250
_DAYS = 30

EventState = Literal["NY", "CO", "CT"]
Event = Literal["merger", "dissolution", "entered_state", "left_state"]
ClosedBy = Literal["company", "state", "any"]
_NAMES: dict[EventState, str] = {"NY": "New York", "CO": "Colorado", "CT": "Connecticut"}

_NY_PAPERS: dict[str, tuple[str, ...]] = {
    "merger": ("CERTIFICATE OF MERGER",),
    "dissolution:company": ("CERTIFICATE OF DISSOLUTION-CANCELLATION",),
    "dissolution:state": ("DISSOLUTION BY PROCLAMATION", "JUDICIAL DISSOLUTION"),
    "entered_state": ("APPLICATION OF AUTHORITY",),
    "left_state": ("SURRENDER OF AUTHORITY", "CERTIFICATE OF TERMINATION"),
}
_CO_PAPERS: dict[str, tuple[str, ...]] = {
    "merger": ("Statement of Merger",),
    "dissolution:company": (
        "Dissolve a Limited Liability Company",
        "Dissolve a Profit Corporation",
        "Dissolve a Nonprofit Corporation",
        "Dissolve an Entity",
        "Dissolve a Limited Partnership",
        "Dissolve an Article 64 GP",
        "Dissolve a Cooperative (Article 56)",
        "Dissolve a Cooperative Association (Article 55)",
        "Dissolve a Limited Partnership Association",
        "Dissolve a Limited Cooperative Association (LCA)",
        "Dissolution of Delinquent Entity",
    ),
    "entered_state": ("Apply for Foreign Entity Authority To transact business in Colorado",),
    "left_state": ("Withdraw Foreign Entity Authority", "Withdrawal of a Foreign Entity"),
}
_CT_PAPERS: dict[str, str] = {
    "merger": "type = 'Merger'",
    "dissolution:company": "type = 'Dissolution'",
    "dissolution:state": (
        "type = 'Administrative Dissolution' and filing_type != 'Notice of Intent to "
        "Dissolve/Revoke'"
    ),
    "entered_state": "type = 'Business Registration'",
    "left_state": "type = 'Withdrawal'",
}
_CO_JOINED = re.compile(r"(?:Entity Id: (\d+), )?(.+) merged", re.IGNORECASE)
_CO_INTO = re.compile(r"Merged (?:in)?to (.+)", re.IGNORECASE)

_ROLE_UNKNOWN = "The register names these in the filing and does not say what became of them."
_COMPANY_FIELDS = (
    "name legal_name business_id business_type status status_since registered formation_place "
    "county address address_label city state zip_code country mailing_name mailing_address "
    "mailing_address_label email email_label industry naics_code principals record_url"
).split()

_GAPS: dict[EventState, str] = {
    "NY": (
        "New York gives a county for a filing and no city. An LLC names no members or managers, "
        "and most companies have no office address, only one for legal papers."
    ),
    "CO": (
        "Colorado names the other party of a merger by name, with its number only when it is "
        "registered there. It closes no company itself, but marks it as delinquent."
    ),
    "CT": (
        "Connecticut lists a merger under one company. The other party is only in the filed "
        "paper, so it is missing here."
    ),
}


def _state_code(value: Any) -> Any:
    text = str(value).strip().upper()
    return next((code for code, name in _NAMES.items() if text == name.upper()), text)


State = Annotated[EventState, BeforeValidator(_state_code)]


class EventSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    event: Event = Field(
        description=(
            "merger names both companies in New York and Colorado. dissolution finds companies "
            "that closed. entered_state finds companies from elsewhere that registered to do "
            "business in the state, and left_state those that ended it."
        )
    )
    state: State | Annotated[list[State], Field(min_length=1, max_length=3)] | None = Field(
        default=None, description="NY, CO or CT, or a list. Leave it out for all three."
    )
    filed_from: date | None = Field(
        default=None, description="Filed on or after this date. Default: 30 days ago."
    )
    filed_to: date | None = Field(default=None, description="Filed on or before this date.")
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the name of a company in the event. Either side of a merger fits.",
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="City of the company in Colorado or Connecticut. New York needs county.",
    )
    county: str | None = Field(
        default=None, min_length=3, max_length=40, description="New York county, such as Kings."
    )
    home_state: str | None = Field(
        default=None,
        min_length=2,
        max_length=30,
        description="State where the company was formed, such as DE or Florida.",
    )
    closed_by: ClosedBy = Field(
        default="company",
        description=(
            "For dissolution. company finds closings that the owners filed. state finds those the "
            "state or a court ordered, mostly for missed reports or taxes."
        ),
    )
    different_names: bool = Field(
        default=False,
        description=(
            "For merger. Leave out mergers of companies with one name, which mostly change a "
            "legal form or a home state."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return.")
    offset: int = Field(default=0, ge=0, le=_MAX_OFFSET, description="Rows to skip, for paging.")

    _letters = field_validator("name")(_some_letters)
    _places = field_validator("city", "county")(_some_city)

    @field_validator("home_state")
    @classmethod
    def check_home(cls, value: str | None) -> str | None:
        if value is None:
            return None
        code = US_STATES.get(value.lower(), value.upper())
        if code not in US_STATES.values():
            raise ValueError("Use a US state, such as DE or Delaware")
        return code

    @model_validator(mode="after")
    def check_dates(self) -> EventSearch:
        if self.filed_to and self.first > self.filed_to:
            raise ValueError("filed_to is before filed_from, which is 30 days ago when left out")
        return self

    @property
    def first(self) -> date:
        return self.filed_from or datetime.now(UTC).date() - timedelta(days=_DAYS)

    @property
    def kinds(self) -> list[str]:
        """The keys of the paper tables."""
        if self.event != "dissolution":
            return [self.event]
        sides = ("company", "state") if self.closed_by == "any" else (self.closed_by,)
        return [f"dissolution:{side}" for side in sides]

    @property
    def states(self) -> list[EventState]:
        asked = [self.state] if isinstance(self.state, str) else self.state or [*_NAMES]
        return [code for code in _NAMES if code in asked]


@dataclass(slots=True)
class _Event:
    """One filing. ``rows`` are its rows in the table of filings."""

    state: EventState
    filing: str
    filed: str
    rows: list[Row]


@dataclass(slots=True)
class _Found:
    events: list[_Event] = field(default_factory=list)
    total: int | None = 0
    notes: list[str] = field(default_factory=list)


def _dates(column: str, options: EventSearch) -> str:
    out = f"{column} >= '{options.first.isoformat()}'"
    if options.filed_to:
        out += f" and {column} < '{(options.filed_to + timedelta(days=1)).isoformat()}'"
    return out


def _home_sql(column: str, code: str) -> str:
    """The registers write DE, Delaware and DELAWARE."""
    name = next(name for name, one in US_STATES.items() if one == code)
    return _in(f"upper({column})", (code, name.upper()))


def _same_name(names: Iterable[JsonValue]) -> bool:
    """Whether the companies differ only in the legal ending, as SAMPLE INC. and SAMPLE LLC."""
    keys = {"".join(_core(_words(str(name)))) for name in names if name}
    return len(keys) == 1


def _cut(state: EventState, most: int) -> str:
    return (
        f"At least {most:,} {_NAMES[state]} filings fit these dates. Only the newest were "
        "checked, so older ones can be missing and there is no total. Use a shorter time."
    )


def _company(facts: Facts) -> Facts:
    out = _filled({name: facts.get(name) for name in _COMPANY_FIELDS})
    if "mailing_address" not in out:
        out.pop("mailing_address_label", None)
    return out


def _event_row(event: _Event, options: EventSearch, today: str, **more: JsonValue) -> Facts:
    """The parts that every event has."""
    first = event.rows[0]
    columns = {
        "NY": ("documenttype", "eff_date", NY_FILINGS, "film_num", "data.ny.gov"),
        "CO": ("historydes", "effectivedate", CO_HISTORY, "transactionid", "data.colorado.gov"),
        "CT": ("filing_type", "effective_date", connecticut.FILINGS, "name", "data.ct.gov"),
    }[event.state]
    document, takes_effect, table, key, host = columns
    effective = max((_text(row, takes_effect) for row in event.rows), default="")
    return {
        "event": options.event,
        "register_state": event.state,
        "filed": event.filed,
        "effective": effective,
        "takes_effect_later": True if effective > today else None,
        "document": _text(first, document),
        "filing_number": event.filing,
        **more,
        "source_url": f"https://{host}/resource/{table}.json?{key}={event.filing}",
    }


class _Reader:
    """One search over the three portals."""

    def __init__(self, options: EventSearch, settings: Settings, http: HttpGateway) -> None:
        self.options = options
        self.portals = _Portals(http, settings.socrata_app_token)
        self.registry = connecticut.ConnecticutRegistryAdapter(settings, http)
        self.wanted = _Wanted(options.name, person=False) if options.name else None
        self.end = options.offset + options.limit
        self.updated: dict[str, str] = {}
        self.today = datetime.now(UTC).date().isoformat()

    async def _connecticut(self, table: str, soql: str, *holds: str) -> list[Row]:
        reply = await self.registry._query(table, soql, *holds)
        self.updated[f"{connecticut.HOST}/{table}"] = reply.updated or ""
        return reply.rows

    # New York

    async def new_york(self) -> _Found:
        options = self.options
        papers = [paper for kind in options.kinds for paper in _NY_PAPERS.get(kind, ())]
        where = [_in("documenttype", papers), _dates("date_filed", options)]
        if options.county:
            forms = sorted(_county_forms(options.county))
            where.append(_in(_squeezed_sql("cnty_prin_ofc"), forms))
        if options.home_state:
            where.append(_home_sql("juris", options.home_state))
        if self.wanted:
            where.append(_name_sql("corp_name", self.wanted))
        condition = " and ".join(where)
        order = "order by date_filed desc,film_num desc"
        merger = options.event == "merger"
        checked = bool(merger or self.wanted)
        most = _MAX_ROWS if checked else self.end
        rows, counted = await asyncio.gather(
            self.portals.query(
                "NY", NY_FILINGS, f"select * where {condition} {order} limit {most}"
            ),
            _none()
            if checked
            else self.portals.query(
                "NY", NY_FILINGS, f"select count(*) as total where {condition}"
            ),
        )
        _check(rows, "New York", "film_num", "date_filed", "corp_name")
        if self.wanted:
            rows = [r for r in rows if self.wanted.rank(_text(r, "corp_name")) is not None]
        found = _Found()
        if merger:
            found.events = _grouped("NY", rows, "film_num", "date_filed")
            # A name or a county fits one party, so the other rows of the filing are read too.
            if self.wanted or options.county or options.home_state or options.different_names:
                found.events = await self._whole(found.events)
            if options.different_names:
                found.events = [
                    one
                    for one in found.events
                    if not _same_name(_text(row, "corp_name") for row in one.rows)
                ]
        else:
            found.events = [
                _Event("NY", _text(row, "film_num"), _text(row, "date_filed"), [row])
                for row in rows
            ]
        _close(found, "NY", counted, len(rows), most, checked)
        return found

    async def _whole(self, events: Sequence[_Event]) -> list[_Event]:
        parts = await _batches(
            [event.filing for event in events],
            lambda some: self.portals.query(
                "NY",
                NY_FILINGS,
                f"select * where {_in('film_num', some)} and "
                f"{_in('documenttype', _NY_PAPERS['merger'])} order by :id limit {_MAX_ROWS}",
            ),
        )
        return _grouped("NY", parts, "film_num", "date_filed")

    async def _show_new_york(self, events: Sequence[_Event]) -> list[Facts]:
        if self.options.event == "merger":
            events = await self._whole(events)
            films = [event.filing for event in events]
            merged = await self.portals.query(
                "NY",
                NY_MERGED,
                f"select * where {_in('film_num', films)} order by :id limit {_MAX_ROWS}",
            )
        else:
            merged = []
        # A party from elsewhere can lack a number in one of the two tables, so its name counts too.
        gone = {
            (_text(row, "film_num"), key)
            for row in merged
            for key in (_text(row, "corpid_num"), " ".join(_words(_text(row, "corp_name"))))
            if key
        }
        numbers = [_text(row, "corpid_num") for event in events for row in event.rows]
        loaded = await self.portals.load(ACTIVE, [number for number in numbers if number])
        out = []
        for event in events:
            sides: dict[bool, list[Facts]] = {True: [], False: []}
            for row in event.rows:
                number = _text(row, "corpid_num")
                filed_as: Facts = {
                    "name": _text(row, "corp_name"),
                    "business_id": number,
                    "business_type": _text(row, "entitytype"),
                    "county": _text(row, "cnty_prin_ofc"),
                    "formation_place": _place(_text(row, "juris")),
                }
                facts = {**_filled(filed_as), **_company(loaded.get(number, {}))}
                # The name on the day of the filing. The company may have another one by now.
                if _words(str(facts["name"])) != _words(str(filed_as["name"])):
                    facts["name_in_filing"] = filed_as["name"]
                party = number or " ".join(_words(_text(row, "corp_name")))
                side = (event.filing, party) in gone
                if facts not in sides[side]:
                    sides[side].append(facts)
            if self.options.event == "merger":
                out.append(self._merger(event, sides[False], sides[True]))
            else:
                (company, *_) = sides[False]
                out.append(_event_row(event, self.options, self.today, company=company))
        return out

    def _merger(
        self, event: _Event, stays: Sequence[Facts], ends: Sequence[Facts], **more: JsonValue
    ) -> Facts:
        names = [one.get("name_in_filing") or one.get("name") for one in (*stays, *ends)]
        # New York leaves the role of some parties from elsewhere open, and gives them no number.
        survivor = next((one for one in stays if one.get("business_id")), None)
        if survivor is None and len(stays) == 1:
            survivor = stays[0]
        others = [one for one in stays if one is not survivor]
        return _event_row(
            event,
            self.options,
            self.today,
            surviving_company=survivor,
            merged_companies=[*ends],
            other_parties=[*others],
            other_parties_label=_ROLE_UNKNOWN if others else None,
            same_name=True if len(names) > 1 and _same_name(names) else None,
            **more,
        )

    # Colorado

    async def colorado(self) -> _Found:
        options = self.options
        papers = [paper for kind in options.kinds for paper in _CO_PAPERS.get(kind, ())]
        if not papers:
            return _Found()
        condition = f"{_in('historydes', papers)} and {_dates('receiveddate', options)}"
        merger = options.event == "merger"
        checked = bool(merger or self._about_company())
        most = _MAX_CHECKED + 1 if checked else self.end
        rows, counted = await asyncio.gather(
            self.portals.query(
                "CO",
                CO_HISTORY,
                f"select * where {condition} order by receiveddate desc,transactionid desc "
                f"limit {most}",
            ),
            _none()
            if checked
            else self.portals.query(
                "CO", CO_HISTORY, f"select count(*) as total where {condition}"
            ),
        )
        _check(rows, "Colorado", "transactionid", "receiveddate", "entityid")
        found = _Found()
        found.events = (
            _grouped("CO", rows, "transactionid", "receiveddate")
            if merger
            else [
                _Event("CO", _text(row, "transactionid"), _text(row, "receiveddate"), [row])
                for row in rows
            ]
        )
        if self._about_company():
            fits = await self._fitting(
                [_text(row, "entityid") for row in rows],
                lambda some: self.portals.query("CO", ENTITIES.dataset, self._co_sql(some)),
            )
            found.events = [
                event
                for event in found.events
                if any(_text(row, "entityid") in fits for row in event.rows)
                or (merger and self._named_in(event))
            ]
        if merger and options.different_names:
            found.events = [event for event in found.events if not _co_same(event)]
        _close(found, "CO", counted, len(rows), most, checked)
        return found

    def _about_company(self) -> bool:
        return bool(self.wanted or self.options.city or self.options.home_state)

    def _named_in(self, event: _Event) -> bool:
        """A party that is not registered in Colorado is only in the comment."""
        only_name = self.wanted and not (self.options.city or self.options.home_state)
        if not only_name or not self.wanted:
            return False
        joined, into = _co_parties(event.rows)
        names = [*(name for _, name in joined), *into]
        return any(self.wanted.rank(name) is not None for name in names)

    def _co_sql(self, some: Sequence[str]) -> str:
        where = [_in("entityid", some)]
        if self.wanted:
            where.append(_name_sql("entityname", self.wanted))
        if self.options.city:
            forms = sorted(_city_forms(self.options.city))
            where.append(_at(ENTITIES, 2, lambda column: _in(_squeezed_sql(column), forms)))
        if self.options.home_state:
            where.append(_home_sql("jurisdictonofformation", self.options.home_state))
        condition = " and ".join(where)
        return f"select entityid as id,entityname as name where {condition} limit {_MAX_ROWS}"

    async def _fitting(
        self, ids: Iterable[str], ask: Callable[[Sequence[str]], Awaitable[list[Row]]]
    ) -> set[str]:
        """Companies of these events that fit the name, the city and the home state."""
        rows = await _batches(sorted({*ids} - {""}), ask)
        return {
            _text(row, "id")
            for row in rows
            if self.wanted is None or self.wanted.rank(_text(row, "name")) is not None
        }

    async def _show_colorado(self, events: Sequence[_Event]) -> list[Facts]:
        if self.options.event == "merger" and events:
            filings = [event.filing for event in events]
            rows = await self.portals.query(
                "CO",
                CO_HISTORY,
                f"select * where {_in('transactionid', filings)} and "
                f"{_in('historydes', _CO_PAPERS['merger'])} order by :id limit {_MAX_ROWS}",
            )
            events = _grouped("CO", rows, "transactionid", "receiveddate")
        numbers = {_text(row, "entityid") for event in events for row in event.rows}
        for event in events:
            numbers |= {number for number, _ in _co_parties(event.rows)[0] if number}
        loaded = await self.portals.load(ENTITIES, numbers)
        out = []
        for event in events:
            if self.options.event != "merger":
                number = _text(event.rows[0], "entityid")
                company = _company(loaded.get(number, {"business_id": number}))
                out.append(_event_row(event, self.options, self.today, company=company))
                continue
            joined, into = _co_parties(event.rows)
            ends = [
                {
                    **_filled({"name": name, "business_id": number}),
                    **_company(loaded.get(number, {})),
                }
                for number, name in joined
            ]
            known = {number for number, _ in joined}
            stays: list[Facts] = []
            brands: list[JsonValue] = []
            for row in event.rows:
                number, comment = _text(row, "entityid"), _text(row, "comment")
                if _CO_INTO.fullmatch(comment) and number not in known:
                    known.add(number)
                    ends.append(_company(loaded.get(number, {"business_id": number})))
                elif _CO_JOINED.fullmatch(comment) and number not in known:
                    known.add(number)
                    stays.append(_company(loaded.get(number, {"business_id": number})))
                name = _text(row, "name")
                if name and name not in brands and name not in {one for _, one in joined}:
                    brands.append(name)
            if not stays:
                stays = [{"name": name} for name in into[:1]]
            out.append(self._merger(event, stays, ends, trade_names_acquired=brands))
        return out

    # Connecticut

    async def connecticut(self) -> _Found:
        options = self.options
        papers = " or ".join(f"({_CT_PAPERS[kind]})" for kind in options.kinds)
        condition = f"({papers}) and {_dates('filing_date', options)}"
        checked = self._about_company()
        most = _MAX_CHECKED + 1 if checked else self.end
        table = connecticut.FILINGS
        rows, counted = await asyncio.gather(
            self._connecticut(
                table,
                f"select * where {condition} order by filing_date desc,name desc limit {most}",
                "account",
                "name",
                "filing_date",
            ),
            _none()
            if checked
            else self._connecticut(table, f"select count(*) as total where {condition}", "total"),
        )
        found = _Found()
        found.events = [
            _Event("CT", _text(row, "name"), _text(row, "filing_date"), [row]) for row in rows
        ]
        if checked:
            fits = await self._fitting(
                [_text(row, "account") for row in rows],
                lambda some: self._connecticut(connecticut.BUSINESSES, self._ct_sql(some), "id"),
            )
            found.events = [
                event for event in found.events if _text(event.rows[0], "account") in fits
            ]
        _close(found, "CT", counted, len(rows), most, checked)
        return found

    def _ct_sql(self, some: Sequence[str]) -> str:
        where = [_in("id", some)]
        if self.wanted:
            where.append(self.wanted.sql("name"))
        if self.options.city:
            where.append(_town_sql("billingcity", self.options.city))
        if self.options.home_state:
            where.append(_home_sql("formation_place", self.options.home_state))
        return f"select id,name where {' and '.join(where)} limit {_MAX_ROWS}"

    async def _show_connecticut(self, events: Sequence[_Event]) -> list[Facts]:
        ids = sorted({_text(event.rows[0], "account") for event in events})
        rows = (
            await self._connecticut(
                connecticut.BUSINESSES,
                f"select * where {_in('id', ids)} order by :id limit {_MAX_ROWS}",
                "id",
            )
            if ids
            else []
        )
        loaded = {_text(row, "id"): connecticut._business(row) for row in rows}
        out = []
        for event in events:
            key = _text(event.rows[0], "account")
            company = _company(loaded.get(key, {}))
            if not company:
                company = {"registry_key": key}
            row = _event_row(event, self.options, self.today, company=company)
            if self.options.event == "merger":
                ended = company.get("status") == "Merged"
                row["other_party"] = (
                    "This company ended in the merger. The table does not name the company it "
                    "joined."
                    if ended
                    else "The table does not name the other company, or say which one goes on. "
                    "This one was not marked as merged when the table was read."
                )
            out.append(row)
        return out

    async def show(self, page: Sequence[_Event]) -> list[Facts]:
        """The finished records, in the order of the page."""
        by_state: dict[EventState, list[_Event]] = {}
        for event in page:
            by_state.setdefault(event.state, []).append(event)
        readers = {
            "NY": self._show_new_york,
            "CO": self._show_colorado,
            "CT": self._show_connecticut,
        }
        parts = await asyncio.gather(*(readers[state](some) for state, some in by_state.items()))
        place = {(event.state, event.filing): spot for spot, event in enumerate(page)}
        rows = [_filled(row) for part in parts for row in part]
        rows.sort(key=lambda row: place[row["register_state"], row["filing_number"]])  # type: ignore[index]
        return rows


async def _none() -> list[Row]:
    return []


async def _batches(
    keys: Sequence[str], ask: Callable[[Sequence[str]], Awaitable[list[Row]]]
) -> list[Row]:
    parts = await asyncio.gather(
        *(ask(keys[start : start + _BATCH]) for start in range(0, len(keys), _BATCH))
    )
    return [row for part in parts for row in part]


def _check(rows: Iterable[Row], state: str, *columns: str) -> None:
    if any(not _text(row, column) for row in rows for column in columns):
        raise UpstreamError(
            f"{state} sent filings without {' or '.join(columns)}, so this is not evidence that "
            "nothing fits"
        )


def _grouped(state: EventState, rows: Iterable[Row], key: str, day: str) -> list[_Event]:
    """One event for each filing number, newest first."""
    events: dict[str, _Event] = {}
    for row in rows:
        number, filed = _text(row, key), _text(row, day)[:10]
        event = events.setdefault(number, _Event(state, number, filed, []))
        event.rows.append(row)
        event.filed = max(event.filed, filed)
    return sorted(events.values(), key=lambda one: (one.filed, one.filing), reverse=True)


def _close(
    found: _Found, state: EventState, counted: Sequence[Row], read: int, most: int, checked: bool
) -> None:
    if not checked:
        total = _text(counted[0], "total") if counted else ""
        if not total.isdigit():
            raise UpstreamError(f"{_NAMES[state]} sent no readable count of its filings")
        found.total = int(total)
    elif read >= most:
        found.total = None
        found.notes.append(_cut(state, most))
    else:
        found.total = len(found.events)


def _co_parties(rows: Iterable[Row]) -> tuple[list[tuple[str, str]], list[str]]:
    """Number and name of the companies that ended, and the names of what they joined."""
    joined: list[tuple[str, str]] = []
    into: list[str] = []
    for row in rows:
        comment = _text(row, "comment")
        if match := _CO_INTO.fullmatch(comment):
            into.append(match[1])
        elif match := _CO_JOINED.fullmatch(comment):
            if (pair := (match[1] or "", match[2])) not in joined:
                joined.append(pair)
    return joined, list(dict.fromkeys(into))


def _co_same(event: _Event) -> bool:
    joined, into = _co_parties(event.rows)
    names = [*(name for _, name in joined), *into]
    return len(names) > 1 and _same_name(names)


_HINTS = {
    "merger": "Widen the dates or drop a filter.",
    "dissolution": (
        "Widen the dates or drop a filter. Set closed_by to any for closings by the state."
    ),
    "entered_state": "Widen the dates or drop a filter.",
    "left_state": "Widen the dates or drop a filter.",
}


class StateEventsAdapter(StateCompaniesAdapter):
    """The state company registers with their events."""

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        super().__init__(settings, http)

    def primitive_capabilities(self) -> set[str]:
        return super().primitive_capabilities() | {CAPABILITY}

    def describe(self) -> ProviderDescriptor:
        base = super().describe()
        return base.model_copy(
            update={
                "description": (
                    f"{base.description} Lists mergers, closings and companies from other states "
                    "that registered lately in New York, Colorado and Connecticut."
                ),
                "attribution": f"{base.attribution}, Connecticut Secretary of the State",
                "capabilities": (
                    *base.capabilities,
                    CapabilityDescriptor(
                        id=CAPABILITY,
                        summary=(
                            "Which companies merged or were acquired and with whom, which closed, "
                            "and which companies from other states just registered to do business "
                            "in New York, Colorado or Connecticut?"
                        ),
                        input_model=EventSearch,
                    ),
                ),
            }
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == CAPABILITY and isinstance(options, EventSearch):
            return await self._events(options)
        return await super().execute(capability_id, options, request_id=request_id)

    async def _events(self, options: EventSearch) -> AdapterResult:
        reader = _Reader(options, self._settings, self._http)
        calls = {"NY": reader.new_york, "CO": reader.colorado, "CT": reader.connecticut}
        not_searched: dict[str, str] = {}
        for state in options.states:
            if state == "NY" and options.city:
                not_searched[state] = "New York gives a county and no city. Set county instead."
            elif state != "NY" and options.county:
                not_searched[state] = f"{_NAMES[state]} gives no county. Set city instead."
            elif state == "CO" and options.kinds == ["dissolution:state"]:
                not_searched[state] = _GAPS["CO"]
        asked = [state for state in options.states if state not in not_searched]
        replies = await asyncio.gather(*(calls[state]() for state in asked), return_exceptions=True)
        found: list[_Found] = []
        failed = 0
        for state, reply in zip(asked, replies, strict=True):
            if isinstance(reply, PergamonError):
                failed += 1
                note_errors([reply])
                not_searched[state] = f"{_NAMES[state]} did not answer. {reply.message}"
            elif isinstance(reply, BaseException):
                raise reply
            else:
                found.append(reply)
        if failed and not found:
            raise next(reply for reply in replies if isinstance(reply, PergamonError))
        events = [event for one in found for event in one.events]
        events.sort(key=lambda one: (one.filed[:10], one.state, one.filing), reverse=True)
        page = events[options.offset : options.offset + options.limit]
        rows = await reader.show(page)
        whole = bool(found) and not failed and all(one.total is not None for one in found)
        total = sum(one.total or 0 for one in found) if whole else None
        end = options.offset + len(page)
        seen = sum(max(len(one.events), one.total or 0) for one in found)
        more = bool(page) and end < seen and end <= _MAX_OFFSET
        last = f" to {options.filed_to}" if options.filed_to else ""
        notes = [f"Filings from {options.first}{last}.", *(n for one in found for n in one.notes)]
        notes[:0] = _unread(reader.portals).values()
        if not found:
            notes.append("No register can answer this. The reasons are under not_searched.")
        elif not rows:
            what = "The offset is past the last event." if options.offset else "No event fits."
            notes.append(f"{what} {_HINTS[options.event]}")
        if options.event == "merger":
            notes.append(
                "These are legal mergers. Many join companies of one owner, and a sale of shares "
                "or assets files no merger. same_name marks a change of legal form."
            )
        if options.event == "entered_state":
            notes.append(
                "Registering is a legal step. It does not show an office, staff or an opening date."
            )
        updated = {
            **{
                f"{host}/{dataset}": day
                for (state, dataset), day in reader.portals.updated.items()
                for host in (f"data.{'ny' if state == 'NY' else 'colorado'}.gov",)
            },
            **reader.updated,
        }
        data: Facts = {
            "events": [*rows],
            "count": len(rows),
            "total": total,
            "not_searched": {**not_searched},
            "missing_by_state": {state: _GAPS[state] for state in options.states},
            "tables_updated": {**updated},
            "note": " ".join((*notes, "Fields without a value are left out.")),
        }
        return AdapterResult(
            data=data,
            primitives=[_filing(row) for row in rows],
            source_urls=[f"https://{table.replace('/', '/d/')}" for table in updated],
            page=Page(total=total, next_cursor=str(end) if more else None),
            cache_ttl_seconds=_CACHE_SECONDS,
            partial=bool(failed or reader.portals.unread),
            attribution=", ".join(
                "Connecticut Secretary of the State" if state == "CT" else _OFFICES[state]
                for state in options.states
                if state not in not_searched
            )
            or None,
        )


def _filing(row: Facts) -> Primitive:
    parts = [row.get("surviving_company"), row.get("company")]
    ended = row.get("merged_companies")
    company = next((one for one in parts if isinstance(one, dict)), {})
    name = str(company.get("name") or f"{row['register_state']} filing {row['filing_number']}")
    others = [
        str(one.get("name"))
        for one in (ended if isinstance(ended, list) else [])
        if isinstance(one, dict)
    ]
    title = f"{name}: {str(row['event']).replace('_', ' ')}"
    if others:
        title += f" with {', '.join(others[:3])}"
    return Filing(
        id=f"{PROVIDER}:{row['register_state']}:{row['filing_number']}",
        provider=PROVIDER,
        title=title[:300],
        entity_name=name[:300],
        form_type=str(row.get("document") or row["event"]),
        filed_at=_moment(row.get("filed")),
        accession_number=str(row["filing_number"]),
        url=str(row["source_url"]),
        attributes=row,
    )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [StateEventsAdapter(settings, http)]
