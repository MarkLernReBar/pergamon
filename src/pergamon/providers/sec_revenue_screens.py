"""Public companies by annual revenue, from the SEC's frames files.

One question needs four files of about 500 KB and the SEC's list of tickers. ``sec_frames`` joins
them to one row per company, which stays in memory for a day.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.company_names import MATCHES, fitting
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.utils import as_object
from pergamon.sec_access import require_contact
from pergamon.sec_financials import SEC_TICKERS_URL, company_list
from pergamon.sec_frames import (
    FRAMES_ROOT,
    REVENUE_LABELS,
    Frame,
    RevenueRow,
    RevenueYear,
    join_frames,
    parse_frame,
)

_HOSTS = ("data.sec.gov", "www.sec.gov")
_FRAME_BYTES = 30_000_000
_NOTE = (
    "Revenue as last filed for the fiscal year that falls mostly in this calendar year, so check "
    "period_end. It is the largest figure under the usual accounting labels, and other_figures "
    "holds what the company reported under the others. A company that files late, reports in "
    "another currency or under international rules, or uses a label of its own, as many banks and "
    "insurers do, is missing. That does not mean it has no revenue."
)


def latest_full_year() -> int:
    """Last year, or the year before it until July, when most annual reports are in."""
    today = datetime.now(UTC).date()
    return today.year - (1 if today.month >= 7 else 2)


class RevenueScreenInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    min_revenue: int | None = Field(
        default=None,
        ge=0,
        le=10**13,
        description="Lowest annual revenue in US dollars, such as 2000000000 for $2 billion.",
    )
    max_revenue: int | None = Field(
        default=None, ge=0, le=10**13, description="Highest annual revenue in US dollars."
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
    company_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="Words of the company's name, its ticker or its CIK.",
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="US state in the company's SEC record, as a code or name, such as OH.",
    )
    listed_only: bool | None = Field(
        default=None,
        description=(
            "true keeps companies with a ticker today. false adds subsidiaries and other firms "
            "that report to the SEC without listed shares, and companies that were bought or "
            "delisted since. Default is true for a list and false with company_name."
        ),
    )
    sort: Literal["revenue_desc", "revenue_asc", "name"] = "revenue_desc"
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=20_000)

    @field_validator("state")
    @classmethod
    def _state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        words = " ".join(re.findall(r"[a-z]+", value.casefold()))
        code = US_STATES.get(words) or words.replace(" ", "").upper()
        if code not in STATE_CODES:
            raise ValueError("Use a US state, such as OH or Ohio")
        return code

    @model_validator(mode="after")
    def _range(self) -> RevenueScreenInput:
        low, high = self.min_revenue, self.max_revenue
        if low is not None and high is not None and low > high:
            raise ValueError("min_revenue is above max_revenue")
        return self


def _public(row: RevenueRow, rank: int, year: int) -> dict[str, JsonValue]:
    found: dict[str, JsonValue] = {
        "rank": rank,
        "cik": row.cik,
        "ticker": row.tickers[0] if row.tickers else None,
        "tickers": list(row.tickers),
        "company_name": row.name,
        "revenue_usd": row.revenue,
        "year": year,
        "period_start": row.period_start,
        "period_end": row.period_end,
        "state": row.state,
        "location": row.place,
        "xbrl_tag": row.label,
        "other_figures": [
            {"xbrl_tag": label, "revenue_usd": value} for label, value in row.other_figures
        ],
        "same_figure_reported_by": list(row.same_figure),
        "accession_number": row.accession,
        "filing_url": row.filing_url,
    }
    return {key: value for key, value in found.items() if value not in (None, [])}


def _organization(row: RevenueRow, facts: dict[str, JsonValue]) -> Primitive:
    ticker = {"ticker": row.tickers[0]} if row.tickers else {}
    return Organization(
        id=f"{SecRevenueScreensAdapter.provider_id}:{facts['year']}:{row.cik}",
        provider=SecRevenueScreensAdapter.provider_id,
        title=row.name,
        name=row.name,
        location=row.place,
        url=row.filing_url,
        summary=(
            f"{row.name} reported ${row.revenue:,} in annual revenue for the year that ended on "
            f"{row.period_end}."
        ),
        identifiers={"cik": row.cik} | ticker,
        attributes=facts,
    )


def _named(options: RevenueScreenInput, held: RevenueYear) -> tuple[set[str], list[str], bool]:
    """Companies that fit the name, those with a part of a year only, and whether words fit."""
    text = options.company_name or ""
    if text.isdecimal():
        cik = text.zfill(10)
        return {cik}, [held.part_year[cik]] if cik in held.part_year else [], True
    found = fitting(text, held.rows, lambda row: (row.name, *row.listed_as, *row.tickers))
    parts = fitting(text, held.part_year.values(), lambda name: (name,))
    near = [name for rank, name in parts if rank < len(MATCHES)]
    return {row.cik for _, row in found}, near, all(rank < len(MATCHES) for rank, _ in found)


class SecRevenueScreensAdapter(SourceAdapter):
    provider_id = "sec-revenue-screens"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory()
        super().__init__()

    def check_configuration(self) -> None:
        require_contact(self._settings, "SEC EDGAR")

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="SEC Public Company Revenue Screens",
            description=(
                "Public companies listed by annual revenue in US dollars, from what "
                "thousands of companies filed with the SEC for one year (XBRL frames)."
            ),
            homepage="https://xbrl.sec.gov/",
            license="U.S. Government public records; SEC fair-access terms apply",
            attribution="U.S. Securities and Exchange Commission (SEC EDGAR)",
            capabilities=(
                CapabilityDescriptor(
                    id="companies.search",
                    summary=(
                        "List public companies by annual revenue, such as those with sales over "
                        "$2 billion in a state, with the fiscal period and filing of each."
                    ),
                    input_model=RevenueScreenInput,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"companies.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "companies.search" or not isinstance(options, RevenueScreenInput):
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        self.check_configuration()
        year = options.year or latest_full_year()
        held = await asyncio.shield(
            self._memory.remember(f"year {year}", lambda: self._read_year(year))
        )
        return await asyncio.to_thread(self._answer, options, year, held)

    # -------------------------------------------------------------- reading

    async def _read_frame(self, label: str, year: int) -> Frame | None:
        result = await self._http.get(
            _frame_url(label, year), allowed_hosts=_HOSTS, max_bytes=_FRAME_BYTES
        )
        if result.status_code == 404:
            return None  # An old label has no file for a new year.
        ensure_success(result, provider=self.provider_id)
        return await asyncio.to_thread(lambda: parse_frame(result.json(), label=label, year=year))

    async def _read_tickers(self) -> dict[str, list[tuple[str, str]]]:
        result = await self._http.get(SEC_TICKERS_URL, allowed_hosts=_HOSTS)
        ensure_success(result, provider=self.provider_id)
        listed: dict[str, list[tuple[str, str]]] = {}
        for cik, title, ticker in company_list(as_object(result.json(), context="SEC ticker map"))[
            0
        ]:
            listed.setdefault(cik, []).append((title, ticker))
        return listed

    async def _read_year(self, year: int) -> RevenueYear:
        # The first file goes alone, so a refusal stops the others.
        first, *labels = REVENUE_LABELS
        found = [await self._read_frame(first, year)]
        found += await asyncio.gather(*(self._read_frame(label, year) for label in labels))
        frames = [frame for frame in found if frame]
        if not frames:
            raise ResourceNotFound(f"The SEC has no revenue file for {year} yet")
        listed = await self._memory.remember("tickers", self._read_tickers)
        return await asyncio.to_thread(join_frames, frames, listed)

    # -------------------------------------------------------------- the answer

    def _answer(self, options: RevenueScreenInput, year: int, held: RevenueYear) -> AdapterResult:
        named, parts, by_words = _named(options, held) if options.company_name else (None, [], True)
        low, high = options.min_revenue, options.max_revenue
        fits = [
            row
            for row in held.rows
            if (low is None or row.revenue >= low)
            and (high is None or row.revenue <= high)
            and (options.state is None or row.state == options.state)
            and (named is None or row.cik in named)
        ]
        listed_only = options.listed_only
        if listed_only is None:
            listed_only = named is None
        one_each: dict[tuple[object, ...], RevenueRow] = {}
        for row in fits:
            if row.tickers or not listed_only:
                one_each.setdefault(row.business, row)
        unlisted = sum(row.business not in one_each for row in fits)
        found = [*one_each.values()]
        if options.sort == "revenue_asc":
            found.sort(key=lambda row: (row.revenue, row.cik))
        elif options.sort == "name":
            found.sort(key=lambda row: (row.name.casefold(), row.cik))
        window = found[options.offset : options.offset + options.limit]
        end = options.offset + len(window)
        shown = [
            _public(row, rank=rank, year=year)
            for rank, row in enumerate(window, options.offset + 1)
        ]
        notes = [_NOTE]
        if options.year is None:
            notes.append(
                f"No year was asked, so this is {year}, the newest one with most annual reports."
            )
        if any(row.same_figure for row in window):
            notes.append(
                "Companies that report the same figure for the same period, such as a parent and "
                "its subsidiary, stand in one row."
            )
        if unlisted:
            notes.append(
                f"{unlisted} more fit but have no ticker today. They are subsidiaries, firms "
                "without listed shares and companies that were bought or delisted since. Set "
                "listed_only to false to add them."
            )
        if parts:
            notes.append(
                f"Only a part of a year is on file for {'; '.join(parts[:5])}, so no annual "
                "revenue is shown for it."
            )
        if found and not by_words:
            notes.append(
                "None of these companies has the words in its name. They only hold the letters."
            )
        if year > latest_full_year():
            notes.append(f"Many annual reports for {year} are not filed yet.")
        if held.unread:
            notes.append(f"{held.unread} rows could not be read and were left out.")
        return AdapterResult(
            data={
                "year": year,
                "currency": "USD",
                "tags_combined": list(held.labels),
                "companies": cast(JsonValue, shown),
                "count": len(shown),
                "total": len(found),
                "left_out_without_ticker": unlisted,
                "total_filers_in_frame": len(held.rows),
                "companies_with_part_of_a_year": len(held.part_year),
                "note": " ".join(notes),
            },
            source_urls=[*(_frame_url(label, year) for label in held.labels), SEC_TICKERS_URL],
            page=Page(next_cursor=str(end) if end < len(found) else None, total=len(found)),
            primitives=[
                _organization(row, facts) for row, facts in zip(window, shown, strict=True)
            ],
        )


def _frame_url(label: str, year: int) -> str:
    return f"{FRAMES_ROOT}/{label}/USD/CY{year}.json"


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [SecRevenueScreensAdapter(settings, http)]
