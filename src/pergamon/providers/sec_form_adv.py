"""Investment advisers by assets, place and type, and the private funds each one reports.

Both operations read what advisers file with the SEC on Form ADV. ``form_adv_lists`` reads the two
daily lists and ``form_adv_reports`` the report of one adviser. Every request goes to one host of
the SEC, so ``sec_access`` names the contact and holds the pause after a block.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterable
from datetime import datetime
from time import monotonic
from typing import Any, Literal, NamedTuple, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.company_names import MATCHES, fitting
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError, UpstreamRateLimited
from pergamon.form_adv_lists import (
    FILES,
    SUMMARY,
    Adviser,
    AdviserList,
    Facts,
    FirmType,
    Register,
    parse_list,
)
from pergamon.form_adv_reports import FundType, KnownTypes, Report, parse_report, type_rows
from pergamon.http import HttpGateway, ensure_success, note_unread
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, free_memory, read_file
from pergamon.providers.utils import if_read

HOST = "reports.adviserinfo.sec.gov"
_LISTS = f"https://{HOST}/reports/CompilationReports"
_INDEX = f"{_LISTS}/CompilationReports.manifest.json"
_PROVIDER = "sec-form-adv"
_MOST_LIST_BYTES = 60_000_000
_MOST_REPORT_BYTES = 80_000_000
_MOST_REPORTS = 60
_REPORTS_AT_ONCE = 4  # The SEC allows ten requests a second.
_REPORT_SECONDS = 45.0
_MOSTLY_FUNDS = 50
_TERRITORIES = {
    "puerto rico": "PR",
    "guam": "GU",
    "virgin islands": "VI",
    "us virgin islands": "VI",
    "american samoa": "AS",
    "northern mariana islands": "MP",
}
_ASSETS_NOTE = (
    "aum is the regulatory assets under management that the adviser filed. It counts gross assets "
    "and money that investors have promised, so it is above net assets. filing_date is the day of "
    "the filing, and most advisers file once a year."
)
_EXEMPT_NOTE = (
    "Exempt reporting advisers (ERA), among them most venture capital firms and smaller private "
    "equity firms, file no total. Read their funds with advisers.funds."
)
_TYPE_NOTE = (
    "The lists do not say what kind of fund an adviser runs. Set fund_type to check the report of "
    "each adviser, or read one with advisers.funds."
)
_STATE_NOTE = (
    "Smaller advisers register with a state and stand in a list of their own. Set registry to "
    "state to search it."
)


class SecFormAdvSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    company_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Business or legal name of the adviser, or its SEC number, such as 801-12345.",
    )
    crd_number: str | None = Field(
        default=None,
        pattern=r"^\d{1,10}$",
        description="CRD number of one adviser, such as 165796.",
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="US state or territory of the main office, as a code or name, such as NY.",
    )
    city: str | None = Field(
        default=None, min_length=2, max_length=60, description="City of the main office."
    )
    firm_type: FirmType | None = Field(
        default=None,
        description=(
            "Registered for registered advisers. ERA for exempt reporting advisers, mostly venture "
            "capital and small private equity firms. They file no total of assets."
        ),
    )
    min_aum: int | None = Field(
        default=None, ge=0, le=10**14, description="Least assets under management in US dollars."
    )
    max_aum: int | None = Field(
        default=None, ge=0, le=10**14, description="Most assets under management in US dollars."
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
    registry: Register | None = Field(
        default=None,
        description=(
            "sec for advisers registered with the SEC, which mostly manage $100 million or more, "
            "and those that report to it. state for smaller advisers that states register. Without "
            "it the SEC list is searched, and the state list too when a name or CRD number is not "
            "in the first."
        ),
    )
    sort: Literal["assets", "assets_ascending", "employees", "name"] = "assets"
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=50_000)

    @field_validator("state")
    @classmethod
    def _state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        words = " ".join(re.findall(r"[a-z]+", value.casefold()))
        code = US_STATES.get(words) or _TERRITORIES.get(words) or words.replace(" ", "").upper()
        if code not in STATE_CODES and code not in _TERRITORIES.values():
            raise ValueError("Use a US state or territory, such as NY or New York")
        return code

    @model_validator(mode="after")
    def _fits(self) -> SecFormAdvSearchInput:
        for least, most in (
            (self.min_aum, self.max_aum),
            (self.min_employees, self.max_employees),
        ):
            if least is not None and most is not None and least > most:
                raise ValueError("The minimum is above the maximum")
        if self.firm_type == "ERA" and self.min_fund_share:
            raise ValueError(
                "Exempt reporting advisers file no total of assets, so none has a share in "
                "funds. Leave out min_fund_share and read their funds with advisers.funds"
            )
        return self

    @property
    def by_assets(self) -> bool:
        return self.min_aum is not None or self.max_aum is not None

    @property
    def registers(self) -> tuple[Register, ...]:
        """The lists to search, each one only when those before it hold nothing."""
        if self.registry:
            return (self.registry,)
        return ("sec", "state") if self.company_name or self.crd_number else ("sec",)


class AdviserFunds(BaseModel, extra="forbid", str_strip_whitespace=True):
    crd_number: str | None = Field(
        default=None, pattern=r"^\d{1,10}$", description="crd_number of advisers.search."
    )
    company_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Name of the adviser, when its number is not known.",
    )
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=5_000)

    @model_validator(mode="after")
    def _one(self) -> AdviserFunds:
        if bool(self.crd_number) == bool(self.company_name):
            raise ValueError("Give either crd_number or company_name")
        return self


def _named(rows: Iterable[Adviser], text: str) -> dict[str, int]:
    """How near the name of each fitting adviser is, by CRD number."""
    rows = [*rows]
    if re.fullmatch(r"80[12]-\d+", text):
        return {row.crd: 0 for row in rows if row.sec_number == text}
    found = fitting(text, rows, lambda row: dict.fromkeys((row.name, row.legal_name)))
    return {row.crd: rank for rank, row in found}


def _within(value: int | None, least: int | None, most: int | None) -> bool:
    if least is None and most is None:
        return True
    return value is not None and (least or 0) <= value and (most is None or value <= most)


def _share(row: Adviser) -> float | None:
    """Percent of the assets in funds. Without assets there is no share."""
    return 100 * (row.fund_assets or 0) / row.assets if row.assets else None


_ORDER: dict[str, Callable[[Adviser], tuple[Any, ...]]] = {
    "assets": lambda row: (row.assets is None, -(row.assets or 0), row.name, row.crd),
    "assets_ascending": lambda row: (row.assets is None, row.assets or 0, row.name, row.crd),
    "employees": lambda row: (row.employees is None, -(row.employees or 0), row.name, row.crd),
    "name": lambda row: (row.name, row.crd),
}


class _Picked(NamedTuple):
    listed: AdviserList
    found: list[Adviser]
    without: int  # Advisers that fit but file no total, so that a range of assets cannot hold them.
    sure: bool  # Something fits, and by whole words when a name was typed.


def _select(listed: AdviserList, options: SecFormAdvSearchInput) -> _Picked:
    city, least = (options.city or "").upper(), options.min_fund_share

    def fits(row: Adviser) -> bool:
        share = _share(row)
        return (
            (not options.crd_number or row.crd == options.crd_number)
            and (not options.state or row.state == options.state)
            and (not city or row.city.upper() == city)
            and (not options.firm_type or row.firm_type == options.firm_type)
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
    ranks: dict[str, int] = {}
    if options.company_name:
        ranks = _named(place, options.company_name)
        place = [row for row in place if row.crd in ranks]
    found = [row for row in place if _within(row.assets, options.min_aum, options.max_aum)]
    found.sort(key=_ORDER[options.sort])
    found.sort(key=lambda row: ranks.get(row.crd, 0) > 1)  # Firms of this very name come first.
    without = sum(row.assets is None for row in place) if options.by_assets else 0
    sure = bool(place) and min(ranks.values(), default=0) < len(MATCHES)
    return _Picked(listed, found, without, sure and bool(found or without))


class SecFormAdvAdapter(SourceAdapter):
    """Advisers from the daily lists, and the funds of one adviser from its report."""

    provider_id = _PROVIDER
    discovery_hosts = (HOST,)

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory()
        self._types: KnownTypes | None = None
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="SEC Form ADV Investment Advisers (IAPD Compilation)",
            description=(
                "Investment advisers, wealth managers and private equity, venture and hedge fund "
                "managers from the SEC's Form ADV lists, with assets under management, "
                "employees, clients, CRD and SEC numbers and their private funds."
            ),
            homepage="https://adviserinfo.sec.gov/compilation",
            license="Public disclosure data of the SEC and the states (Form ADV).",
            attribution=(
                "U.S. Securities and Exchange Commission, Investment Adviser Public Disclosure"
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="advisers.search",
                    input_model=SecFormAdvSearchInput,
                    summary=(
                        "Which investment advisers, wealth managers and private equity or hedge "
                        "fund managers manage a given range of assets in a state? Search SEC Form "
                        "ADV by name, CRD number, state, city, adviser type, fund type, employees "
                        "or assets under management (AUM)."
                    ),
                ),
                CapabilityDescriptor(
                    id="advisers.funds",
                    input_model=AdviserFunds,
                    summary=(
                        "How much does this private equity, venture or hedge fund firm manage, and "
                        "which funds does it run? With the type, gross assets and number of owners "
                        "of each private fund."
                    ),
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"advisers.search", "advisers.funds"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "advisers.search" and isinstance(options, SecFormAdvSearchInput):
            return await self._search(options)
        if capability_id == "advisers.funds" and isinstance(options, AdviserFunds):
            return await self._funds(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    # -------------------------------------------------------------- reading

    async def _read_list(self, register: Register) -> AdviserList:
        """The index names the newest file, so no request guesses a date."""
        result = await self._http.get(_INDEX, allowed_hosts=(HOST,))
        ensure_success(result, provider=_PROVIDER)
        body = result.json()
        files = body.get("files") if isinstance(body, dict) else None
        dated: list[tuple[datetime, str]] = []
        for row in files if isinstance(files, list) else []:
            name = str(row.get("name")) if isinstance(row, dict) else ""
            if match := re.fullmatch(rf"{FILES[register][0]}_(\d\d_\d\d_\d{{4}})\.xml\.gz", name):
                dated.append((datetime.strptime(match[1], "%m_%d_%Y"), name))
        if not dated:
            raise UpstreamError("The SEC's index names no list of advisers")
        file = await read_file(
            self._http,
            self._settings,
            provider=_PROVIDER,
            url=f"{_LISTS}/{max(dated)[1]}",
            allowed_hosts=(HOST,),
            max_bytes=_MOST_LIST_BYTES,
        )
        found = await asyncio.to_thread(parse_list, file.content, register, file.source_url)
        free_memory()
        return found

    async def _list(self, register: Register) -> AdviserList:
        """A caller that gives up leaves the read running for the next one."""
        return await asyncio.shield(
            self._memory.remember(register, lambda: self._read_list(register))
        )

    async def _report(self, crd: str) -> tuple[Report, str]:
        async def build() -> tuple[Report, str]:
            file = await read_file(
                self._http,
                self._settings,
                provider=_PROVIDER,
                url=_report_url(crd),
                allowed_hosts=(HOST,),
                max_bytes=_MOST_REPORT_BYTES,
            )
            report = await asyncio.to_thread(parse_report, file.content)
            if report.crd != crd:
                raise UpstreamError("The SEC sent the report of another adviser")
            return report, file.source_url

        return await self._memory.remember(f"report {crd}", build)

    # -------------------------------------------------------------- answers

    async def _search(self, options: SecFormAdvSearchInput) -> AdapterResult:
        lists: list[AdviserList] = []
        picks: list[_Picked] = []
        for register in options.registers:
            lists.append(await self._list(register))
            picks.append(await asyncio.to_thread(_select, lists[-1], options))
            if picks[-1].sure:
                break
        # The last list, unless only an earlier one holds a name with these letters.
        picked = max(reversed(picks), key=lambda one: (one.sure, bool(one.found)))
        listed, found, without = picked.listed, picked.found, picked.without
        if options.city and not found:
            city = options.city.upper()
            if not any(row.city.upper() == city for listed in lists for row in listed.advisers):
                raise InvalidOptions(
                    f"No adviser in this list has its main office in {options.city}"
                )
        urls, notes, more = [_INDEX, *(one.url for one in lists)], [_ASSETS_NOTE], Facts()
        if options.fund_type:
            shown, rows, after = await self._of_type(options, found, urls, more)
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
        if without or options.min_fund_share or any(row.exempt for row in shown):
            notes.append(_EXEMPT_NOTE)
        if listed.register == "sec":
            notes.append(_STATE_NOTE)
        if not found:
            notes.append(
                "No adviser fits in the lists that were searched. That does not prove that a firm "
                "gives no advice, as some do not have to file."
            )
        if options.state or options.city:
            hidden = sum(not row.state for row in listed.advisers if not row.country)
            notes.append(
                f"{hidden:,} advisers of this list work from a home and state no address, so a "
                "search by place leaves them out."
            )
        if found and not picked.sure:
            notes.append(
                "None of these advisers has the words in its name. They only hold the letters."
            )
        if unread := sum(one.unread for one in lists):
            notes.append(f"{unread} entries without a name or number were left out.")
        return AdapterResult(
            data={
                "query": options.company_name,
                "crd_number": options.crd_number,
                "state": options.state,
                "firm_type": options.firm_type,
                "lists_searched": [one.register for one in lists],
                "generated_on": listed.generated,
                "firms_indexed": sum(len(one.advisers) for one in lists),
                "total_matches": len(found),
                "returned_count": len(rows),
                "left_out_without_total": without,
                **more,
                "note": " ".join(notes),
                "advisers": cast(JsonValue, rows),
            },
            source_urls=urls,
            primitives=[_organization(row, facts) for row, facts in zip(shown, rows, strict=True)],
            page=Page(
                # Advisers of the wrong fund type are not known before their report is opened.
                total=None if options.fund_type else len(found),
                next_cursor=str(after) if after < len(found) else None,
            ),
        )

    async def _of_type(
        self,
        options: SecFormAdvSearchInput,
        found: list[Adviser],
        urls: list[str],
        data: Facts,
    ) -> tuple[list[Adviser], list[Facts], int]:
        """Open reports in the order of the list until enough advisers fit."""
        if self._types is None:
            self._types = await asyncio.to_thread(KnownTypes, self._settings.lakehouse_dir)
        known = self._types
        shown: list[Adviser] = []
        rows: list[Facts] = []
        unread: list[JsonValue] = []
        problems: list[UpstreamError] = []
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
                    problems.append(problem)
                    unread.append(
                        {"name": row.name, "crd_number": row.crd, "problem": problem.message}
                    )
                at += 1
                kinds = known.get(row)
                if kinds and kinds[0][0] == options.fund_type:
                    shown.append(row)
                    rows.append({**row.facts(), "private_funds_by_type": type_rows(kinds)})
                    urls.append(_report_url(row.crd))
        await asyncio.to_thread(known.save)
        if stopped and at == options.offset:
            raise stopped
        data |= {
            "reports_opened": opened,
            "advisers_checked": at - options.offset,
            "candidates_not_opened_yet": len(found) - at,
        }
        if stopped or unread:
            note_unread(errors=[stopped] if stopped else problems)
        if stopped:
            data["stopped"] = stopped.message
        if unread:
            data["reports_not_readable"] = unread
        return shown, rows, at

    async def _funds(self, options: AdviserFunds) -> AdapterResult:
        crd = options.crd_number or await self._number(options.company_name or "")
        report, url = await self._report(crd)
        entry = await if_read(self._listed(crd))
        listed = entry[0] if entry else None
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
        if unsized := sum(fund.gross_assets is None for fund in report.funds):
            notes.append(f"{unsized} funds state no size, so the totals leave them out.")
        if entry is None:
            notes.append(
                "The entry of this adviser in the SEC's lists could not be read just now, so its "
                "name and size are missing."
            )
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
        return AdapterResult(
            data={
                "adviser": cast(JsonValue, facts),
                "private_funds": len(report.funds),
                "gross_assets_of_all_funds_usd": total,
                "funds_by_type": type_rows(report.by_type()),
                "funds": cast(JsonValue, [fund.facts() for fund in shown]),
                "note": " ".join(notes),
            },
            source_urls=[url, f"{SUMMARY}/{crd}"],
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
        )

    async def _listed(self, crd: str) -> tuple[Adviser | None]:
        """The adviser in the SEC's lists, or (None,) when they do not hold it."""
        for register in FILES:
            for row in (await self._list(register)).advisers:
                if row.crd == crd:
                    return (row,)
        return (None,)

    async def _number(self, name: str) -> str:
        """The CRD number of the one adviser with this name."""
        fits: list[Adviser] = []
        for register in FILES:
            advisers = (await self._list(register)).advisers
            ranks = await asyncio.to_thread(_named, advisers, name)
            fits = [row for row in advisers if ranks.get(row.crd, len(MATCHES)) < len(MATCHES)]
            same = [row for row in fits if ranks[row.crd] < 2]
            if len(same) == 1 or len(fits) == 1:
                return (same or fits)[0].crd
            if fits:
                break
        if not fits:
            raise ResourceNotFound(
                f"No current adviser is named {name!r}. Small fund managers may not have to file."
            )
        fits.sort(key=lambda row: (ranks[row.crd] > 1, *_ORDER["assets"](row)))
        some = "; ".join(f"{row.name} ({row.crd})" for row in fits[:6])
        raise InvalidOptions(
            f"{len(fits)} advisers fit {name!r}. Use the crd_number of one: {some}"
        )


def _report_url(crd: str) -> str:
    return f"https://{HOST}/reports/ADV/{crd}/PDF/{crd}.pdf"


def _organization(row: Adviser, facts: Facts) -> Primitive:
    kind = "exempt reporting" if row.exempt else "registered"
    size = f" ${row.assets:,} under management, filed {row.filed}." if row.assets else ""
    place = ", ".join(filter(None, (row.city, row.state, row.country))) or None
    labels = ["statutory", "sec_form_adv", row.firm_type.casefold()]
    return Organization(
        id=f"{_PROVIDER}:{row.crd}",
        provider=_PROVIDER,
        title=row.name,
        name=row.name,
        legal_name=row.legal_name or None,
        website=row.website or None,
        industry="Investment advice",
        headquarters=place,
        location=place,
        url=row.url,
        summary=f"Investment adviser, {kind}.{size}",
        identifiers={"crd_number": row.crd}
        | ({"sec_number": row.sec_number} if row.sec_number else {}),
        labels=labels + ["private_funds"] * row.private_funds,
        attributes=facts,
    )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [SecFormAdvAdapter(settings, http)]
