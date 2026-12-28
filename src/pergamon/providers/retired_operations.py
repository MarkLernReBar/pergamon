"""Operations that moved, under their old IDs, for callers that saved them.

Each one takes its old options, asks the operation that replaced it and gives the answer its old
field names back. Nothing is read or worked out here. ``ProviderRegistry`` ranks these operations
behind all others, so a new caller finds the replacement.

Two of them stood on a provider of their own, which comes back with them. The others stood on a
provider that still exists.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal, cast

from pydantic import (
    BaseModel,
    Field,
    JsonValue,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from pergamon.banks import US_STATES
from pergamon.company_names import name_words
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, PergamonError, UpstreamError
from pergamon.form_adv_lists import Register
from pergamon.form_adv_reports import FundType
from pergamon.http import HttpGateway, note_errors
from pergamon.primitives import Observation, Primitive
from pergamon.providers import osha_violations, sec_form_adv, sec_revenue_screens, warn_notices
from pergamon.providers.asbestos_contractors import ASBESTOS
from pergamon.providers.base import SourceAdapter
from pergamon.providers.osha_files import OLDER
from pergamon.providers.pest_control_licenses import PEST_CONTROL
from pergamon.providers.state_license_lists import LicenseFilters, LicenseLists, LicenseSearch

Facts = dict[str, JsonValue]
TwoLetters = Annotated[str, StringConstraints(pattern=r"^[A-Za-z]{2}$")]


@dataclass(frozen=True, slots=True)
class Retired:
    """One operation that moved, and how to answer it from the one that replaced it."""

    descriptor: CapabilityDescriptor
    replaced_by: str
    run: Callable[[Any], Awaitable[AdapterResult]]


def _moved(
    capability: str,
    replaced_by: str,
    subject: str,
    model: type[BaseModel],
    run: Callable[[Any], Awaitable[AdapterResult]],
) -> Retired:
    summary = f"Old ID, kept for saved calls. Use {replaced_by} instead. {subject}"
    return Retired(
        CapabilityDescriptor(id=capability, summary=summary, input_model=model), replaced_by, run
    )


class _WithRetired(SourceAdapter):
    """Offers operations that moved, beside those of ``adapter`` where the provider still exists."""

    def __init__(
        self,
        operations: Iterable[Retired],
        described: ProviderDescriptor,
        adapter: SourceAdapter | None = None,
    ) -> None:
        self._operations = {one.descriptor.id: one for one in operations}
        self._described = described
        self._adapter = adapter
        self.provider_id = described.id
        if adapter:
            self.cacheable = adapter.cacheable
            self.discovery_hosts = adapter.discovery_hosts
        super().__init__()

    @property
    def retired_operations(self) -> dict[str, str]:
        """The operation that replaced each one, by its own ID. The registry reads it."""
        return {key: one.replaced_by for key, one in self._operations.items()}

    def describe(self) -> ProviderDescriptor:
        offered = (
            *self._described.capabilities,
            *(one.descriptor for one in self._operations.values()),
        )
        return self._described.model_copy(update={"capabilities": offered})

    def check_configuration(self) -> None:
        if self._adapter:
            self._adapter.check_configuration()

    def configured_options(self) -> dict[str, list[str]]:
        return self._adapter.configured_options() if self._adapter else {}

    def primitive_capabilities(self) -> set[str]:
        held = self._adapter.primitive_capabilities() if self._adapter else set[str]()
        return held | self._operations.keys()

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if moved := self._operations.get(capability_id):
            return await moved.run(options)
        if self._adapter is None:
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        return await self._adapter.execute(capability_id, options, request_id=request_id)


# Translation


async def _ask(
    reader: SourceAdapter, capability: str, model: type[BaseModel], **values: object
) -> AdapterResult:
    return await reader.execute(capability, _options(model, **values), request_id="retired")


def _options(model: type[BaseModel], **values: object) -> BaseModel:
    """The options of the new operation. It can refuse a value that the old one took."""
    try:
        return model.model_validate({name: v for name, v in values.items() if v is not None})
    except ValidationError as exc:
        raise InvalidOptions(str(exc.errors()[0]["msg"]).removeprefix("Value error, ")) from exc


def _renamed(row: Mapping[str, JsonValue], names: Mapping[str, str]) -> Facts:
    """The row under its old names. Fields that came later stay, as they do no harm."""
    return {names.get(name, name): value for name, value in row.items()}


def _reworded(text: JsonValue, names: Mapping[str, str]) -> str:
    """A note that names options and fields as the old operation does."""
    words = "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
    return re.sub(rf"\b(?:{words})\b", lambda found: names[found[0]], str(text or ""))


def _facts(result: AdapterResult) -> Facts:
    return cast(Facts, result.data)


def _rows(data: Facts, name: str) -> list[Facts]:
    return cast(list[Facts], data.get(name) or [])


def _primitives(
    result: AdapterResult, change: Callable[[Primitive, Facts], dict[str, object]]
) -> list[Primitive]:
    """The same records with the old provider, ID and names. Each holds its row as attributes."""
    return [
        one.model_copy(update=change(one, cast(Facts, one.attributes)))
        for one in cast(list[Any], result.primitives)
    ]


# OSHA inspections


class OshaSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    company: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="Words in the name of the inspected site. Leave out Inc and LLC.",
    )
    state: TwoLetters | None = Field(default=None, description="Two letters.")
    city: str | None = Field(default=None, min_length=2, max_length=60)
    zip_code: str | None = Field(default=None, pattern=r"^\d{5}$")
    naics: str | None = Field(
        default=None,
        pattern=r"^\d{2,6}$",
        description="Trade, by industry code or its first digits. 238 is all trade contractors.",
    )
    reason: osha_violations.Reason | None = Field(default=None, description="Why OSHA came.")
    opened_from: date | None = Field(
        default=None, description="Only inspections that started on or after this date."
    )
    opened_to: date | None = Field(
        default=None, description="Only inspections that started on or before this date."
    )
    limit: int = Field(default=20, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=10_000)

    @model_validator(mode="after")
    def check(self) -> OshaSearch:
        if not any((self.company, self.state, self.city, self.zip_code, self.naics)):
            raise ValueError("Give a company, state, city, zip_code or naics")
        if self.opened_from and self.opened_to and self.opened_from > self.opened_to:
            raise ValueError("opened_from is after opened_to")
        if self.company and not re.search(r"[^\W_]", self.company):
            raise ValueError("company needs a letter or a digit")
        return self


class OshaGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    inspection_number: str = Field(
        pattern=r"^\d{1,12}$", description="OSHA activity number, from inspections.search."
    )


_OSHA_NAMES = {
    "activity_nr": "inspection_number",
    "establishment_name": "company",
    "naics_code": "naics",
    "open_date": "opened",
    "close_date": "closed",
    "violation_count": "violations",
    "total_current_penalty": "fines_usd",
    "total_initial_penalty": "first_fines_usd",
    "source_url": "record_url",
}
_OSHA_WITHDRAWN = (
    "A violation with maybe_withdrawn lost its fine later, and OSHA may have deleted it."
)


def _osha_row(row: Mapping[str, JsonValue]) -> Facts:
    people = row.get("employees_at_site")
    return _renamed(row, _OSHA_NAMES) | {
        "employees_at_site": None if people is None else str(people)
    }


def _osha_result(result: AdapterResult, data: Facts, notes: Sequence[str]) -> AdapterResult:
    told = _reworded(_facts(result)["note"], _OSHA_NAMES).replace(osha_violations.CHUNK_NOTE, "")
    data |= {
        "incomplete": _facts(result)["not_a_clean_record"],
        "note": " ".join([*told.split(), *notes]),
    }

    def change(one: Primitive, row: Facts) -> dict[str, object]:
        row = _osha_row(row)
        number = str(row["inspection_number"])
        return {
            "id": f"osha-enforcement:{number}",
            "provider": "osha-enforcement",
            "identifiers": {"inspection_number": number},
            "attributes": row,
        }

    return result.model_copy(update={"data": data, "primitives": _primitives(result, change)})


def _osha(reader: SourceAdapter, settings: Settings) -> list[Retired]:
    async def read(options: OshaSearch, **changed: object) -> AdapterResult:
        asked: dict[str, object] = {
            "company_name": options.company,
            "state": options.state,
            "city": options.city,
            "zip_code": options.zip_code,
            "naics": options.naics,
            "reason": options.reason,
            "opened_from": options.opened_from,
            "opened_to": options.opened_to,
            "sort": "newest",
            "limit": options.limit,
            "offset": options.offset,
        }
        return await _ask(
            reader, "inspections.search", osha_violations.InspectionSearch, **(asked | changed)
        )

    async def search(options: OshaSearch) -> AdapterResult:
        """The newest first over all years, from the daily files and then from the older API."""
        first = date.fromisoformat(OLDER)
        if options.opened_to and options.opened_to < first:
            result = await read(options)
            rows = _rows(_facts(result), "inspections")
            return answer(options, result, rows, bool(_facts(result)["more_may_follow"]), [])
        result = await read(options, opened_from=max(options.opened_from or first, first))
        rows = _rows(_facts(result), "inspections")
        total = cast(int, _facts(result)["total_matches"])
        more = options.offset + len(rows) < total
        if more or (options.opened_from and options.opened_from >= first):
            return answer(options, result, rows, more, [])
        if not settings.dol_api_key:
            part = answer(options, result, rows, False, [osha_violations.NO_KEY])
            return part.model_copy(update={"partial": True, "retry_helps": False})
        if len(rows) == options.limit:
            return answer(options, result, rows, True, [])
        try:
            older = await read(
                options,
                opened_to=first - timedelta(days=1),
                limit=options.limit - len(rows),
                offset=max(0, options.offset - total),
            )
        except PergamonError as exc:
            if not rows:
                raise
            note_errors([exc])
            told = f"The years before 2016 could not be read. {exc.message}"
            part = answer(options, result, rows, True, [told])
            return part.model_copy(update={"partial": True})
        # Each part keeps its own warnings. A sentence that both give is said once.
        told = f"{_facts(result)['note']} {_facts(older)['note']}"
        note = " ".join(dict.fromkeys(re.split(r"(?<=\.) ", told)))
        joined = older.model_copy(
            update={
                "data": _facts(older) | {"note": note},
                "partial": result.partial or older.partial,
                "primitives": [*result.primitives, *older.primitives],
                "source_urls": [*result.source_urls, *older.source_urls],
            }
        )
        rows += _rows(_facts(older), "inspections")
        return answer(options, joined, rows, bool(_facts(older)["more_may_follow"]), [])

    def answer(
        options: OshaSearch, result: AdapterResult, rows: list[Facts], more: bool, notes: list[str]
    ) -> AdapterResult:
        shown = [_osha_row(row) for row in rows]
        end = str(options.offset + len(shown))
        data: Facts = {
            "inspections": cast(JsonValue, shown),
            "count": len(shown),
            "more_may_follow": more,
        }
        found = _osha_result(result, data, [*notes, _OSHA_WITHDRAWN])
        return found.model_copy(update={"page": Page(next_cursor=end if more else None)})

    async def get(options: OshaGet) -> AdapterResult:
        result = await _ask(
            reader,
            "inspections.get",
            osha_violations.InspectionGet,
            activity_nr=options.inspection_number,
        )
        data = _facts(result)
        return _osha_result(
            result,
            {
                "inspection": _osha_row(cast(Facts, data["inspection"])),
                "violations": data["violations"],
            },
            [_OSHA_WITHDRAWN],
        )

    return [
        _moved(
            "inspections.search",
            "osha-violations:inspections.search",
            "OSHA inspections by company, place, trade and date, the newest first.",
            OshaSearch,
            search,
        ),
        _moved(
            "inspections.get",
            "osha-violations:inspections.get",
            "One OSHA inspection with its violations.",
            OshaGet,
            get,
        ),
    ]


# Layoff notices


class LayoffSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    states: list[warn_notices.StateName] = Field(
        default_factory=list,
        max_length=51,
        description=(
            "States to search, as names or two letters, such as NJ. Leave out to search every "
            "state that Pergamon reads, which takes longer."
        ),
    )
    company: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the employer's name, in any order. Endings such as Inc are ignored.",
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
        description="Word in the industry, such as warehousing. Only some states give it.",
    )
    action: Literal["closure", "layoff"] | None = Field(
        default=None, description="Keep only site closings or only layoffs, where a state says it."
    )
    min_workers: int | None = Field(
        default=None, ge=1, le=100_000, description="Fewest workers affected."
    )
    notice_from: date | None = Field(
        default=None, description="First day of the notice. Default is 365 days before notice_to."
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

    @model_validator(mode="after")
    def _window(self) -> LayoffSearch:
        start, end = self.window()
        if start > end:
            raise ValueError("notice_from is after notice_to")
        if (end - start).days > 1_100:
            raise ValueError("Search at most three years of notices at a time")
        if self.effective_from and self.effective_to and self.effective_from > self.effective_to:
            raise ValueError("effective_from is after effective_to")
        return self

    def window(self) -> tuple[date, date]:
        end = self.notice_to or datetime.now(UTC).date()
        return self.notice_from or end - timedelta(days=365), end


class LayoffStates(BaseModel, extra="forbid"):
    pass


_LAYOFF_NAMES = {
    "employees_affected": "workers",
    "employees_as_written": "workers_as_written",
    "layoff_type": "action_as_written",
}


def _layoff_row(row: Mapping[str, JsonValue]) -> Facts:
    found = _renamed(row, _LAYOFF_NAMES)
    if found.get("action_as_written") is None:
        found.pop("action_as_written", None)
    return found


def _layoffs(reader: SourceAdapter) -> list[Retired]:
    def change(one: Primitive, row: Facts) -> dict[str, object]:
        return {
            "id": one.id.replace(reader.provider_id, "layoff-notices", 1),
            "provider": "layoff-notices",
            "attributes": _layoff_row(row),
        }

    async def search(options: LayoffSearch) -> AdapterResult:
        start, end = options.window()
        result = await _ask(
            reader,
            "layoffs.search",
            warn_notices.NoticeSearch,
            states=options.states,
            company_name=options.company,
            min_employees=options.min_workers,
            notice_from=start,
            notice_to=end,
            **options.model_dump(
                include={"place", "industry", "action", "effective_from", "effective_to"}
                | {"limit", "offset"}
            ),
        )
        held = _facts(result)
        data: Facts = {
            "notices": [_layoff_row(row) for row in _rows(held, "notices")],
            "count": held["returned_count"],
            "total": held["total_matches"],
            "by_state": held["by_state"],
            "states_read": held["queried_states"],
            "not_read": held["not_read"],
            "notice_from": held["notice_from"],
            "notice_to": held["notice_to"],
            "note": _reworded(held["note"], {"company_name": "company"} | _LAYOFF_NAMES),
        }
        if "undated_notices" in held:
            data["undated_notices"] = [_layoff_row(r) for r in _rows(held, "undated_notices")]
        return result.model_copy(update={"data": data, "primitives": _primitives(result, change)})

    async def states(options: LayoffStates) -> AdapterResult:
        result = await _ask(reader, "states.list", warn_notices.StateOptions)
        return result.model_copy(update={"primitives": _primitives(result, change)})

    return [
        _moved(
            "notices.search",
            "warn-notices:layoffs.search",
            "Layoff and plant closing notices (WARN) that employers sent to a state.",
            LayoffSearch,
            search,
        ),
        _moved(
            "states.list",
            "warn-notices:states.list",
            "States whose layoff notices can be read.",
            LayoffStates,
            states,
        ),
    ]


# Investment advisers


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
    state: TwoLetters | None = Field(
        default=None, description="Two-letter state of the main office, such as TX."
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
        description="Least percent of the assets that sits in private and other pooled funds.",
    )
    fund_type: FundType | None = Field(
        default=None,
        description=(
            "Keep advisers whose largest private funds are of this type, such as private_equity. "
            "This opens the report of each adviser, up to 60 in one call."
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


_ADVISER_NAMES = {
    "firm_name": "name",
    "state_registrations": "states",
    "legal_form": "company_form",
    "aum": "assets_managed_usd",
    "discretionary_aum": "discretionary_assets_usd",
    "account_count": "accounts",
    "filing_date": "filed_on",
    "source_url": "record_url",
}
_ADVISER_STATUS = {"registered": "Registered", "exempt_reporting": "ERA"}


def _adviser_row(row: Mapping[str, JsonValue]) -> Facts:
    found = _renamed(row, _ADVISER_NAMES)
    if found.get("legal_name") == found.get("name"):
        found.pop("legal_name", None)
    if kind := found.get("firm_type"):
        found["status"] = "exempt_reporting" if kind == "ERA" else "registered"
    return {name: value for name, value in found.items() if value not in (None, "", [])}


def _adviser_result(result: AdapterResult, data: Facts) -> AdapterResult:
    def change(one: Primitive, row: Facts) -> dict[str, object]:
        return {
            "id": one.id.replace("sec-form-adv", "iapd", 1),
            "provider": "iapd",
            "attributes": _adviser_row(row),
        }

    names = _ADVISER_NAMES | {"company_name": "name"}
    data["notes"] = [_reworded(_facts(result)["note"], names)]
    return result.model_copy(
        update={
            "data": data,
            "primitives": _primitives(result, change),
            "license": "Public disclosure data of the SEC and the states.",
            "attribution": (
                "U.S. Securities and Exchange Commission, Investment Adviser Public Disclosure"
            ),
        }
    )


def _advisers(reader: SourceAdapter) -> list[Retired]:
    async def search(options: AdviserSearch) -> AdapterResult:
        result = await _ask(
            reader,
            "advisers.search",
            sec_form_adv.SecFormAdvSearchInput,
            company_name=options.name,
            firm_type=_ADVISER_STATUS.get(options.status or ""),
            min_aum=options.min_assets,
            max_aum=options.max_assets,
            **options.model_dump(exclude={"name", "status", "min_assets", "max_assets"}),
        )
        held = _facts(result)
        data: Facts = {
            "register": options.registry,
            "list_date": held["generated_on"],
            "advisers": [_adviser_row(row) for row in _rows(held, "advisers")],
            "advisers_found": held["total_matches"],
            "left_out_without_total": held["left_out_without_total"],
        }
        later = ("reports_opened", "advisers_checked", "candidates_not_opened_yet")
        for name in (*later, "stopped", "reports_not_readable"):
            if name in held:
                data[name] = held[name]
        return _adviser_result(result, data)

    async def funds(options: AdviserFunds) -> AdapterResult:
        result = await _ask(
            reader,
            "advisers.funds",
            sec_form_adv.AdviserFunds,
            company_name=options.name,
            **options.model_dump(exclude={"name"}),
        )
        held = _facts(result)
        data: Facts = {name: value for name, value in held.items() if name != "note"}
        data["adviser"] = _adviser_row(cast(Facts, held["adviser"]))
        return _adviser_result(result, data)

    return [
        _moved(
            "advisers.search",
            "sec-form-adv:advisers.search",
            "Investment advisers by name, place, employees and assets.",
            AdviserSearch,
            search,
        ),
        _moved(
            "advisers.funds",
            "sec-form-adv:advisers.funds",
            "The private funds of one investment adviser.",
            AdviserFunds,
            funds,
        ),
    ]


# Public companies by revenue


class RevenueSearch(BaseModel, extra="forbid"):
    min_revenue_usd: int | None = Field(
        default=None, ge=0, description="Lowest annual revenue in US dollars, such as 2000000000."
    )
    max_revenue_usd: int | None = Field(
        default=None, ge=0, description="Highest annual revenue in US dollars."
    )
    year: int | None = Field(
        default=None,
        ge=2009,
        le=2100,
        description=(
            "Calendar year that holds most of the fiscal year. Default is last year, or the year "
            "before it until July, when most annual reports are in."
        ),
    )
    state: TwoLetters | None = Field(
        default=None, description="Two letters of the US state in the company's SEC record."
    )
    listed_only: bool = Field(
        default=True,
        description=(
            "Keep companies with a ticker. False adds subsidiaries and other firms that report to "
            "the SEC without listed shares."
        ),
    )
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=20_000)

    @model_validator(mode="after")
    def _range(self) -> RevenueSearch:
        low, high = self.min_revenue_usd, self.max_revenue_usd
        if low is None and high is None:
            raise ValueError("Give min_revenue_usd, max_revenue_usd or both")
        if low is not None and high is not None and low > high:
            raise ValueError("min_revenue_usd is above max_revenue_usd")
        return self


_REVENUE_NAMES = {"company_name": "company", "location": "place", "xbrl_tag": "label"}


def _revenue_row(row: Mapping[str, JsonValue]) -> Facts:
    return {"tickers": [], "place": None} | _renamed(row, _REVENUE_NAMES)


def _by_revenue(reader: SourceAdapter) -> list[Retired]:
    most = 10**13  # The new option ends here, far above the revenue of any company.

    async def search(options: RevenueSearch) -> AdapterResult:
        low, high = options.min_revenue_usd, options.max_revenue_usd
        result = await _ask(
            reader,
            "companies.search",
            sec_revenue_screens.RevenueScreenInput,
            min_revenue=None if low is None else min(low, most),
            max_revenue=None if high is None else min(high, most),
            **options.model_dump(include={"year", "state", "listed_only", "limit", "offset"}),
        )
        held = _facts(result)
        rows = [_revenue_row(row) for row in _rows(held, "companies")]
        return result.model_copy(
            update={
                "data": {
                    "year": held["year"],
                    "currency": held["currency"],
                    "companies": rows,
                    "count": held["count"],
                    "total": held["total"],
                    "companies_with_revenue_in_files": held["total_filers_in_frame"],
                    "left_out_without_ticker": held["left_out_without_ticker"],
                    "note": _reworded(held["note"], _REVENUE_NAMES),
                },
                "attribution": "U.S. Securities and Exchange Commission",
                "primitives": [
                    Observation(
                        id=f"sec:revenue:{row['cik']}:{row['period_end']}",
                        provider="sec",
                        title=f"{row['company']} revenue, year ending {row['period_end']}",
                        metric="annual_revenue",
                        value=row["revenue_usd"],
                        unit="USD",
                        url=str(row["filing_url"]),
                        identifiers={"cik": str(row["cik"])},
                        dimensions={"period_end": row["period_end"], "label": row["label"]},
                    )
                    for row in rows
                ],
            }
        )

    return [
        _moved(
            "companies.by_revenue",
            "sec-revenue-screens:companies.search",
            "Public companies by annual revenue.",
            RevenueSearch,
            search,
        )
    ]


# Licenses of two trades


class TradeLicenses(LicenseFilters, extra="forbid", str_strip_whitespace=True):
    trade: Literal["asbestos", "pest_control"] = Field(
        description="asbestos covers CA, DE, FL, IL, VA and WA. pest_control covers CA, FL, NY and "
        "TX."
    )
    company: str | None = Field(
        default=None, min_length=2, max_length=120, description="Name or trade name."
    )
    work: str | None = Field(
        default=None,
        min_length=3,
        max_length=60,
        description="Words of the licensed work, such as termite, fumigation, lawn or structural. "
        "Only the pest control lists name it.",
    )
    status: Literal["active", "any"] = Field(
        default="active",
        description="active leaves out expired, closed and revoked licenses, and those whose "
        "status the state does not say.",
    )
    limit: int = Field(default=25, ge=1, le=200)

    @model_validator(mode="after")
    def check_name(self) -> TradeLicenses:
        if self.company and not name_words(self.company):
            raise ValueError("The company name has no letters or digits")
        return self


_LICENSE_NAMES = {
    "licensing_state": "license_state",
    "company_name": "company",
    "expiration_date": "expires",
    "issued_on": "issued",
    "state": "address_state",
    "restrictions": "limits",
    "revoked_on": "revoked",
}
_LICENSE_NUMBERS = {"UBI": "business_number", "CSLB": "contractor_license_number"}


def _license_row(row: Mapping[str, JsonValue]) -> Facts:
    found = _renamed(row, _LICENSE_NAMES)
    kind, _, number = str(found.pop("secondary_id", "")).partition(" ")
    return found | ({_LICENSE_NUMBERS[kind]: number} if kind in _LICENSE_NUMBERS else {})


def _trades(http: HttpGateway) -> list[Retired]:
    lists = {
        "asbestos": LicenseLists(http, ASBESTOS),
        "pest_control": LicenseLists(http, PEST_CONTROL),
    }

    def change(one: Primitive, row: Facts) -> dict[str, object]:
        row = _license_row(row)
        number = row.get("license_number") or row.get("business_number") or row["company"]
        return {
            "id": f"business-licenses:trade:{row['license_state']}:{number}",
            "provider": "business-licenses",
            "attributes": row,
        }

    async def search(options: TradeLicenses) -> AdapterResult:
        result = await lists[options.trade].search(
            LicenseSearch(
                company_name=options.company,
                active_only=options.status == "active",
                **options.model_dump(exclude={"trade", "company", "work", "status"}),
            ),
            options.work,
            exact=True,
        )
        held = _facts(result)
        rows = _rows(held, "contractors" if options.trade == "asbestos" else "licenses")
        read = cast(dict[str, Facts], held["lists_read"])
        ended = held.get("not_active_left_out", 0)
        data: Facts = {
            "trade": options.trade,
            "licenses": [_license_row(row) for row in rows],
            "count": held["count"],
            "total": held["total"],
            "not_active_left_out": ended,
            "lists_read": {
                state: _renamed(one, {"agency": "publisher"}) for state, one in read.items()
            },
            "not_searched": held["not_searched"],
            "note": _reworded(held["note"], {"active_only to false": "status to any"}),
        }
        return result.model_copy(update={"data": data, "primitives": _primitives(result, change)})

    return [
        _moved(
            "trade_licenses.search",
            "business-licenses:pest_control_licenses.search",
            "For asbestos use asbestos-contractors:contractors.search. State licenses of "
            "asbestos and pest control companies.",
            TradeLicenses,
            search,
        )
    ]


# Assembly


def _provider(id: str, name: str, described: str, like: SourceAdapter) -> ProviderDescriptor:
    return like.descriptor.model_copy(
        update={
            "id": id,
            "name": name,
            "description": f"Old ID, kept for saved calls. Use {like.provider_id}. {described}",
            "capabilities": (),
        }
    )


def restore(
    adapters: Sequence[SourceAdapter], settings: Settings, http: HttpGateway
) -> list[SourceAdapter]:
    """The adapters with the operations that moved. Both IDs share one reader and what it holds."""
    held = {adapter.provider_id: adapter for adapter in adapters}
    osha, warn = held["osha-violations"], held["warn-notices"]
    added = {
        "iapd": _advisers(held["sec-form-adv"]),
        "sec": _by_revenue(held["sec-revenue-screens"]),
        "business-licenses": _trades(http),
    }
    moved = [
        _WithRetired(
            _osha(osha, settings),
            _provider(
                "osha-enforcement",
                "OSHA inspections and fines (old ID)",
                "Workplace safety inspections by federal and state OSHA offices.",
                osha,
            ),
        ),
        _WithRetired(
            _layoffs(warn),
            _provider(
                "layoff-notices",
                "State layoff notices (old ID)",
                "Layoffs and site closings that employers reported to US states.",
                warn,
            ),
        ),
    ]
    return [
        *(
            _WithRetired(added[one.provider_id], one.descriptor, one)
            if one.provider_id in added
            else one
            for one in adapters
        ),
        *moved,
    ]
