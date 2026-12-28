"""Layoffs and site closings that employers reported to a state under the federal WARN Act.

The law makes most employers with 100 or more workers give 60 days' notice of a closing or a large
layoff. No federal list exists. ``layoff_readers`` reads the list of each state, and this module
searches them together. A state that could not be read is named in every answer, so an empty result
is never taken for a quiet state.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections import Counter
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Literal, cast

from pydantic import AfterValidator, BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, PergamonError, UpstreamError
from pergamon.http import HttpGateway, note_errors, note_unread
from pergamon.primitives import Event, Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.layoff_readers import (
    NOT_READ,
    PROVIDER,
    STATES,
    Listing,
    Notice,
    open_detail,
)

_KEEP_SECONDS = 10_800.0
_STATE_SECONDS = 60.0
_AT_ONCE = 12
_DETAILS = 8
_GAP = 1.0
_DEFAULT_DAYS = 365
_COMPANY_DAYS = 1_095
_MOST_DAYS = 1_100
_FEW_STATES = 5
_ABOUT = (
    "Notices that employers sent to the state. The law covers most employers with 100 or more "
    "workers, so smaller layoffs are often missing. A notice is a plan. The number and dates can "
    "change, and a company can file more than one notice for the same event."
)
_WORDS_OUT = frozenset("the inc llc llp lp ltd co corp corporation company incorporated".split())


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.findall(r"\w+", re.sub(r"['.\u2019]", "", text)))


def _named(wanted: str, company: str) -> bool:
    """Every word of the asked name stands in the company name, or the name goes on differently.

    So Walmart finds Wal-Mart, and Genen finds Genentech.
    """
    asked = [w for w in _plain(wanted).split() if w not in _WORDS_OUT] or _plain(wanted).split()
    words = _plain(company).split()
    joined = "".join(asked)
    return set(asked) <= set(words) or (
        len(joined) >= 5 and any("".join(words[n:]).startswith(joined) for n in range(len(words)))
    )


def _state(value: str) -> str:
    text = _plain(value)
    if text in ("washington dc", "dc", "district of columbia"):
        return "DC"
    names = {_plain(s.name): code for code, s in STATES.items()}
    names |= {_plain(name): code for code, (name, _) in NOT_READ.items()}
    code = text.upper() if text.upper() in {*STATES, *NOT_READ} else names.get(text)
    if code is None:
        raise ValueError(
            f"{value} is not a US state. Use a name or two letters, such as Ohio or OH"
        )
    return code


StateName = Annotated[str, AfterValidator(_state)]


class NoticeSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: StateName | None = Field(
        default=None,
        max_length=30,
        description=(
            "State to search, as a name or two letters, such as TX. Leave out to search every "
            "state that Pergamon reads, which takes longer."
        ),
    )
    states: list[StateName] = Field(
        default_factory=list, max_length=51, description="Several states, in place of state."
    )
    company_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the employer's name, in any order, such as Wells Fargo.",
    )
    place: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description="City or county of the site, or part of its address, such as Newark.",
    )
    industry: str | None = Field(
        default=None,
        min_length=3,
        max_length=80,
        description=(
            "Word in the industry, such as warehousing. Only some states give the industry, and "
            "the others are left out."
        ),
    )
    action: Literal["closure", "layoff"] | None = Field(
        default=None, description="Keep only site closings or only layoffs, where a state says it."
    )
    min_employees: int | None = Field(
        default=None, ge=1, le=1_000_000, description="Fewest workers affected."
    )
    notice_from: date | None = Field(
        default=None,
        description=(
            "First day of the notice. Default is one year before notice_to, or three years with "
            "company_name. Name up to five states to go back further."
        ),
    )
    notice_to: date | None = Field(
        default=None, description="Last day of the notice, included. Default is today."
    )
    effective_from: date | None = Field(
        default=None, description="Keep notices whose layoffs start on or after this day."
    )
    effective_to: date | None = Field(
        default=None, description="Keep notices whose layoffs start on or before this day."
    )
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=20_000)

    @field_validator("states")
    @classmethod
    def _once(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))

    def asked(self) -> list[str]:
        """The named states. An empty list means every state."""
        return list(dict.fromkeys([*([self.state] if self.state else []), *self.states]))

    @model_validator(mode="after")
    def _window(self) -> NoticeSearch:
        start, end = self.window()
        if start > end:
            raise ValueError("notice_from is after notice_to")
        if (end - start).days > _MOST_DAYS and not 0 < len(self.asked()) <= _FEW_STATES:
            raise ValueError("Name one to five states to search more than three years of notices")
        if self.effective_from and self.effective_to and self.effective_from > self.effective_to:
            raise ValueError("effective_from is after effective_to")
        return self

    def window(self) -> tuple[date, date]:
        end = self.notice_to or datetime.now(UTC).date()
        back = _COMPANY_DAYS if self.company_name else _DEFAULT_DAYS
        return self.notice_from or end - timedelta(days=back), end


class StateOptions(BaseModel, extra="forbid"):
    pass


def _most(notice: Notice) -> int | None:
    """The largest number a list gives, for a filter only. It is never shown as the count."""
    if notice.workers is not None:
        return notice.workers
    numbers = re.findall(r"\d[\d,]*", notice.workers_text or "")
    return max((int(n.replace(",", "")) for n in numbers), default=None)


class WarnNoticesAdapter(SourceAdapter):
    provider_id = PROVIDER

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._memory = Memory(_KEEP_SECONDS)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="State layoff notices (WARN)",
            description=(
                f"Layoffs and site closings that employers reported to {len(STATES)} US states "
                "under the WARN Act, with the site, number of workers, notice date and layoff date."
            ),
            homepage="https://www.dol.gov/agencies/eta/layoffs/warn",
            license="Public records of each state. The state's own terms apply.",
            attribution="The labor or workforce agency of the state in each row",
            capabilities=(
                CapabilityDescriptor(
                    id="layoffs.search",
                    summary=(
                        "Which companies filed layoff or plant closing notices (WARN) in a state, "
                        "how many workers and when?"
                    ),
                    input_model=NoticeSearch,
                ),
                CapabilityDescriptor(
                    id="states.list",
                    summary=(
                        "Which states' layoff notices can be read, what each list gives and why "
                        "the other states are missing?"
                    ),
                    input_model=StateOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"layoffs.search", "states.list"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "states.list":
            return self._states()
        return await self._search(cast(NoticeSearch, options))

    async def _list(self, code: str, start: date, end: date) -> Listing:
        # Whole months, so that a search tomorrow finds today's copy.
        start = start.replace(day=1)

        async def read() -> Listing:
            async with asyncio.timeout(_STATE_SECONDS):
                return await STATES[code].read(self._http, start, end)

        key = f"{code}:{start.isoformat()}:{end.isoformat()}"
        try:
            return await self._memory.remember(key, read)
        except TimeoutError as exc:
            raise UpstreamError(f"The list of {STATES[code].name} took too long") from exc

    async def _search(self, options: NoticeSearch) -> AdapterResult:
        start, end = options.window()
        asked = options.asked() or list(STATES)
        readable = [code for code in asked if code in STATES]
        if not readable:
            why = " ".join(f"{NOT_READ[code][0]}. {NOT_READ[code][1]}" for code in asked)
            raise InvalidOptions(
                f"Pergamon cannot read the layoff notices of {why} Look at the state's own site. "
                "states.list shows the states that can be read."
            )
        gate = asyncio.Semaphore(_AT_ONCE)

        async def one(code: str) -> Listing | PergamonError:
            async with gate:
                try:
                    return await self._list(code, start, end)
                except PergamonError as exc:
                    return exc
                except (ValueError, TypeError, LookupError, AttributeError) as exc:
                    # The file of one state in an unknown shape must not hide the other states.
                    fault = UpstreamError(f"{STATES[code].name} sent a list Pergamon cannot read")
                    fault.__cause__ = exc
                    return fault

        lists = await asyncio.gather(*(one(code) for code in readable))
        failed = {
            code: found.message
            for code, found in zip(readable, lists, strict=True)
            if isinstance(found, PergamonError)
        }
        note_errors(found for found in lists if isinstance(found, PergamonError))
        good = [
            (code, found)
            for code, found in zip(readable, lists, strict=True)
            if isinstance(found, Listing)
        ]
        if not good:
            raise next(found for found in lists if isinstance(found, PergamonError))
        rows = [
            notice
            for _, found in good
            for notice in found.notices
            if self._fits(notice, options, start, end)
        ]
        # The number of these states stands on a page for each notice, too many to open them all.
        no_count = [code for code, _ in good if code in _NO_COUNT and options.min_employees]
        if no_count and not options.asked():
            rows = [notice for notice in rows if notice.state not in _NO_COUNT]
        rows.sort(key=lambda n: (n.company.casefold(), n.state))
        rows.sort(key=lambda n: (n.dated() or (date.min, date.min))[1], reverse=True)
        notes = [_ABOUT]
        if options.notice_from is None:
            notes.append(
                f"Only notices since {start.isoformat()} were searched, as no notice_from was "
                "given. Set it to an earlier day for older ones."
            )
        opened: list[str] = []
        shown = [replace(n) for n in rows[options.offset : options.offset + options.limit]]
        waiting = [notice for notice in shown if notice.detail]
        for number, notice in enumerate(waiting[:_DETAILS]):
            if number:
                await asyncio.sleep(_GAP)
            url = notice.detail or ""
            try:
                await open_detail(self._http, notice)
                opened.append(url)
            except PergamonError as exc:
                note_unread()
                notes.append(f"The page of one {STATES[notice.state].name} notice did not open.")
                if exc.upstream_status in (401, 403, 429):
                    break
        if len(waiting) > _DETAILS:
            notes.append(
                f"{len(waiting) - _DETAILS} more rows have details on their own page, linked under "
                "source_url. Ask for a narrower search to have them opened."
            )
        if no_count:
            names = ", ".join(STATES[code].name for code in no_count)
            notes.append(
                f"The lists of {names} leave out the number of workers. "
                + (
                    "Rows that proved too small on their own page were dropped from this page."
                    if options.asked()
                    else "Name such a state to have its notices opened."
                )
            )
        if options.industry:
            silent = [
                STATES[code].name
                for code, found in good
                if found.notices and not any(n.industry for n in found.notices)
            ]
            if silent:
                notes.append(f"Without an industry in their list: {', '.join(silent)}.")
        if options.min_employees:
            any_size = options.model_copy(update={"min_employees": None})
            unknown = sum(
                notice.state not in _NO_COUNT
                and _most(notice) is None
                and self._fits(notice, any_size, start, end)
                for _, found in good
                for notice in found.notices
            )
            if unknown:
                notes.append(
                    f"{unknown} more fit but give no number of workers. They are left out."
                )
        notes += [found.note for _, found in good if found.note]
        undated: list[Notice] = []
        if unread := sum(found.unread for _, found in good):
            notes.append(f"{unread} rows of any year have no readable date and were left out.")
            if options.company_name:
                named = (n for _, found in good for n in found.undated)
                undated = [n for n in named if _named(options.company_name, n.company)]
        if undated:
            notes.append("undated_notices fit the name, but their list gives no date for them.")
        missing = {NOT_READ[code][0]: NOT_READ[code][1] for code in asked if code in NOT_READ}
        missing |= {STATES[code].name: f"{message}." for code, message in failed.items()}
        if not options.asked():
            notes.append(f"{len(NOT_READ)} states are not read at all. states.list names them.")
        if missing:
            notes.append("States under not_read are not in this answer.")
        following = options.offset + len(shown)
        fewest = options.min_employees or 0
        shown = [n for n in shown if (most := _most(n)) is None or most >= fewest]
        more = following < len(rows)
        data: dict[str, JsonValue] = {
            "query": options.company_name,
            "state": options.state,
            "notices": [self._row(notice) for notice in shown],
            "returned_count": len(shown),
            "total_matches": len(rows),
            "by_state": dict(Counter(notice.state for notice in rows).most_common()),
            "covered_states": [*STATES],
            "queried_states": [*(code for code, _ in good)],
            "unavailable_states": [*sorted(failed)],
            "not_read": cast(JsonValue, missing),
            "notice_from": start.isoformat(),
            "notice_to": end.isoformat(),
            "note": " ".join(notes),
        }
        if undated:
            data["undated_notices"] = [self._row(notice) for notice in undated[: options.limit]]
        return AdapterResult(
            data=data,
            source_urls=[*dict.fromkeys(url for _, found in good for url in found.urls), *opened],
            page=Page(next_cursor=str(following) if more else None, total=len(rows)),
            primitives=[self._event(notice) for notice in shown],
            partial=bool(failed),
        )

    @staticmethod
    def _fits(notice: Notice, options: NoticeSearch, start: date, end: date) -> bool:
        dated = notice.dated()
        if not dated or dated[0] > end or dated[1] < start:
            return False
        if options.company_name and not _named(options.company_name, notice.company):
            return False
        if options.place:
            where = _plain(f"{notice.address or ''} {notice.city or ''} {notice.county or ''}")
            if f" {_plain(options.place)} " not in f" {where} ":
                return False
        if options.industry and _plain(options.industry) not in _plain(notice.industry or ""):
            return False
        if options.action and options.action not in (notice.action or ""):
            return False
        if options.min_employees and notice.state not in _NO_COUNT:
            most = _most(notice)
            if most is None or most < options.min_employees:
                return False
        first, last = notice.effective_date, notice.effective_until or notice.effective_date
        if options.effective_from and (not last or last < options.effective_from):
            return False
        return not (options.effective_to and (not first or first > options.effective_to))

    @staticmethod
    def _row(notice: Notice) -> dict[str, JsonValue]:
        state = STATES[notice.state]
        row: dict[str, JsonValue] = {
            "company": notice.company,
            "state": notice.state,
            "address": notice.address,
            "city": notice.city,
            "county": notice.county,
            "employees_affected": notice.workers,
            "notice_date": _iso(notice.notice_date),
            "effective_date": _iso(notice.effective_date),
            "layoff_type": notice.action_text,
            "action": notice.action,
            "source_url": notice.link or notice.detail or state.page,
            "list_url": state.page,
        }
        extra: dict[str, JsonValue] = {
            "employees_as_written": notice.workers_text,
            "received_date": _iso(notice.received_date),
            "notice_month": notice.posted_month,
            "effective_until": _iso(notice.effective_until),
            "effective_as_written": notice.effective_text,
            "is_update": True if notice.is_update else None,
            "reason": notice.reason,
            "industry": notice.industry,
            "notice_number": notice.number,
            "notice_link": notice.link,
            "detail_page": notice.detail,
        }
        day = notice.notice_date or notice.received_date
        if day and notice.effective_date and (day - notice.effective_date).days > 120:
            extra["check"] = (
                "The layoff date is long before the notice, so one of them may be wrong."
            )
        if notice.state == "IN" and not notice.notice_date:
            extra["check"] = (
                "The list gives no notice date. received_date is the day of a revision, from the "
                "employer's name in the list."
                if day
                else "The list gives no date for this notice."
            )
        return row | {key: value for key, value in extra.items() if value is not None}

    def _event(self, notice: Notice) -> Event:
        def at(day: date | None) -> datetime | None:
            return datetime.combine(day, time(), UTC) if day else None

        given = notice.dated()
        workers = notice.workers_text or notice.workers
        address = notice.address or ""
        city = None if notice.city and notice.city in address else notice.city
        where = ", ".join(filter(None, (address, city, notice.county, notice.state)))
        key = "-".join(_plain(f"{notice.company} {where} {given and given[0]}").split())[:160]
        return Event(
            id=f"{self.provider_id}:{notice.state.lower()}:{key}",
            provider=self.provider_id,
            title=f"{notice.company} {notice.action or 'layoff'} notice, {notice.state}",
            summary=f"{workers} workers" if workers else None,
            name=f"{notice.company} {notice.action or 'layoff'} notice",
            url=notice.link or STATES[notice.state].page,
            published_at=at(notice.notice_date or notice.received_date),
            start_at=at(notice.effective_date),
            end_at=at(notice.effective_until),
            location=where,
            organizer=notice.company,
            identifiers={"state": notice.state},
            labels=[
                "layoff_notice",
                *([notice.action] if notice.action else []),
                "statutory",
                "warn_notice",
                notice.state.lower(),
                *([notice.action_text.casefold()] if notice.action_text else []),
            ],
            attributes=self._row(notice),
        )

    def _states(self) -> AdapterResult:
        rows: list[dict[str, JsonValue]] = [
            {
                "code": state.code,
                "state": state.name,
                "gives": state.gives,
                "note": state.note or None,
                "list_url": state.page,
            }
            for state in sorted(STATES.values(), key=lambda s: s.name)
        ]
        primitives: list[Primitive] = [
            Observation(
                id=f"{self.provider_id}:state:{row['code']}",
                provider=self.provider_id,
                title=f"{row['state']} layoff notices",
                metric="layoff_list_fields",
                value=row["gives"],
                url=str(row["list_url"]),
                attributes=row,
            )
            for row in rows
        ]
        return AdapterResult(
            data={
                "states": cast(JsonValue, rows),
                "count": len(rows),
                "not_read": {name: why for name, why in sorted(NOT_READ.values())},
                "note": _ABOUT,
            },
            source_urls=["https://www.dol.gov/agencies/eta/layoffs/warn"],
            primitives=primitives,
        )


_NO_COUNT = frozenset({"AZ", "AR", "DE", "KS", "ME", "VT"})


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value else None


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [WarnNoticesAdapter(settings, http)]
