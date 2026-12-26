"""Screen US public companies by annual revenue using SEC EDGAR XBRL Frames.

Reads the official U.S. Securities and Exchange Commission (SEC) XBRL Frames API on
``data.sec.gov`` with zero API keys:

- ``/api/xbrl/frames/us-gaap/RevenueFromContractWithCustomerExcludingAssessedTax/USD/CY{year}.json``
- ``/api/xbrl/frames/us-gaap/Revenues/USD/CY{year}.json``
- ``/api/xbrl/frames/us-gaap/SalesRevenueNet/USD/CY{year}.json`` (optional historical tag)
- ``https://www.sec.gov/files/company_tickers.json`` (CIK to ticker lookup)

Each frame is ~350–500 KB of JSON covering thousands of public filers for a single calendar
year. Frames are parsed in a worker thread into compact frozen tuples and cached for 24 hours
so screening queries stay fast and use minimal memory.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.utils import as_list, as_object

SEC_DATA_HOST = "data.sec.gov"
SEC_WWW_HOST = "www.sec.gov"
_ALLOWED_HOSTS = (SEC_DATA_HOST, SEC_WWW_HOST)
_FRAMES_BASE = f"https://{SEC_DATA_HOST}/api/xbrl/frames/us-gaap"
_TICKERS_URL = f"https://{SEC_WWW_HOST}/files/company_tickers.json"
_HOMEPAGE = "https://xbrl.sec.gov/"

_PRIMARY_TAGS: tuple[str, ...] = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
)
_FALLBACK_TAGS: tuple[str, ...] = ("SalesRevenueNet",)
_CACHE_TTL_SECONDS = 86_400.0
_TIMEOUT_SECONDS = 30.0
_DEFAULT_YEAR = 2024
_MIN_YEAR = 2018
_MAX_YEAR = 2026

SortOrder = Literal["revenue_desc", "revenue_asc", "name"]


def _normalize_state(value: str) -> str | None:
    cleaned = " ".join(re.findall(r"[a-z]+", value.casefold()))
    code = US_STATES.get(cleaned) or cleaned.replace(" ", "").upper()
    return code if code in STATE_CODES else None


def _clean(value: object) -> str | None:
    text = " ".join(str(value or "").split())
    return text or None


@dataclass(frozen=True, slots=True)
class _RevenueRow:
    cik: str
    entity_name: str
    search_blob: str
    ticker: str | None
    revenue_usd: int
    period_start: str | None
    period_end: str | None
    location: str | None
    state: str | None
    accession: str | None
    xbrl_tag: str


@dataclass(frozen=True, slots=True)
class _YearSnapshot:
    year: int
    rows: tuple[_RevenueRow, ...]
    source_urls: tuple[str, ...]
    tags_loaded: tuple[str, ...]


class RevenueScreenInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    min_revenue: int | None = Field(
        default=None,
        ge=0,
        le=10_000_000_000_000,
        description="Minimum annual revenue in US dollars (for example, 2000000000 for $2B).",
    )
    max_revenue: int | None = Field(
        default=None,
        ge=0,
        le=10_000_000_000_000,
        description="Maximum annual revenue in US dollars.",
    )
    year: int = Field(
        default=_DEFAULT_YEAR,
        ge=_MIN_YEAR,
        le=_MAX_YEAR,
        description="Calendar year frame to screen (default 2024; 2018 to 2026).",
    )
    company_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="Optional company name or stock ticker substring filter.",
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="Optional US state code or full name matching the filer's SEC location.",
    )
    sort: SortOrder = Field(
        default="revenue_desc",
        description="Order results by revenue_desc (default), revenue_asc, or name.",
    )
    limit: int = Field(
        default=20,
        ge=1,
        le=100,
        description="Maximum companies to return.",
    )
    offset: int = Field(
        default=0,
        ge=0,
        le=10_000,
        description="Companies to skip for paging.",
    )

    @field_validator("state")
    @classmethod
    def _validate_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        code = _normalize_state(value)
        if not code:
            raise ValueError(f"Unknown US state: {value!r}")
        return code

    @model_validator(mode="after")
    def _check_bounds(self) -> RevenueScreenInput:
        if (
            self.min_revenue is not None
            and self.max_revenue is not None
            and self.min_revenue > self.max_revenue
        ):
            raise ValueError("min_revenue cannot exceed max_revenue")
        return self


def _parse_tickers(raw: JsonValue) -> dict[str, str]:
    mapping = as_object(raw, context="SEC company tickers")
    tickers: dict[str, str] = {}
    for entry in mapping.values():
        if not isinstance(entry, dict):
            continue
        cik_raw = entry.get("cik_str")
        ticker = _clean(entry.get("ticker"))
        if cik_raw is not None and ticker:
            try:
                cik = str(int(str(cik_raw))).zfill(10)
            except ValueError:
                continue
            tickers.setdefault(cik, ticker.upper())
    return tickers


def _parse_frame(raw: JsonValue, *, tag: str) -> list[dict[str, JsonValue]]:
    payload = as_object(raw, context=f"SEC XBRL frame {tag}")
    if "taxonomy" not in payload or "data" not in payload:
        raise UpstreamError(f"SEC XBRL frame {tag} did not return expected XBRL structure")
    items = as_list(payload.get("data"), context=f"SEC XBRL frame {tag} data")
    return [as_object(item, context=f"SEC XBRL frame {tag} row") for item in items]


def _merge_frames(
    year: int,
    frames: list[tuple[str, list[dict[str, JsonValue]]]],
    tickers: dict[str, str],
    source_urls: list[str],
) -> _YearSnapshot:
    by_cik: dict[str, _RevenueRow] = {}
    # Order matters: primary ASC 606 tag first, then general Revenues, then legacy SalesRevenueNet.
    priority = {
        "RevenueFromContractWithCustomerExcludingAssessedTax": 0,
        "Revenues": 1,
        "SalesRevenueNet": 2,
    }
    chosen_priority: dict[str, int] = {}

    for tag, items in frames:
        tag_rank = priority.get(tag, 9)
        for item in items:
            cik_val = item.get("cik")
            val_raw = item.get("val")
            name = _clean(item.get("entityName"))
            if cik_val is None or val_raw is None or not name:
                continue
            try:
                cik = str(int(str(cik_val))).zfill(10)
                revenue = int(round(float(str(val_raw))))
            except (TypeError, ValueError):
                continue
            loc = _clean(item.get("loc"))
            state = loc[3:5].upper() if loc and loc.startswith("US-") and len(loc) >= 5 else None
            start = _clean(item.get("start"))
            end = _clean(item.get("end"))
            accn = _clean(item.get("accn"))
            ticker = tickers.get(cik)
            search_blob = f"{name} {ticker or ''} {cik}".casefold()

            row = _RevenueRow(
                cik=cik,
                entity_name=name,
                search_blob=search_blob,
                ticker=ticker,
                revenue_usd=revenue,
                period_start=start,
                period_end=end,
                location=loc,
                state=state,
                accession=accn,
                xbrl_tag=tag,
            )
            existing = by_cik.get(cik)
            if existing is None:
                by_cik[cik] = row
                chosen_priority[cik] = tag_rank
                continue
            prev_rank = chosen_priority[cik]
            # Prefer a later period end, then higher-priority tag, then higher reported figure.
            if (end or "") > (existing.period_end or "") or (
                (end or "") == (existing.period_end or "")
                and (
                    tag_rank < prev_rank
                    or (tag_rank == prev_rank and revenue > existing.revenue_usd)
                )
            ):
                by_cik[cik] = row
                chosen_priority[cik] = tag_rank

    rows = tuple(sorted(by_cik.values(), key=lambda r: (-r.revenue_usd, r.entity_name)))
    return _YearSnapshot(
        year=year,
        rows=rows,
        source_urls=tuple(source_urls),
        tags_loaded=tuple(tag for tag, _ in frames),
    )


def _filing_url(cik: str, accession: str | None) -> str:
    cik_num = str(int(cik))
    if accession:
        compact = accession.replace("-", "")
        return f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{compact}/{accession}-index.htm"
    return f"https://www.sec.gov/edgar/browse/?CIK={cik}"


class SecRevenueScreensAdapter(SourceAdapter):
    provider_id = "sec-revenue-screens"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory(ttl_seconds=_CACHE_TTL_SECONDS)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="SEC Public Company Revenue Screens",
            description=(
                "Screen and rank US public companies by annual revenue in USD across thousands of "
                "SEC filers for a given calendar year using official SEC EDGAR XBRL Frames."
            ),
            homepage=_HOMEPAGE,
            license="U.S. Government public records; SEC fair-access terms apply",
            attribution="U.S. Securities and Exchange Commission (SEC EDGAR)",
            capabilities=(
                CapabilityDescriptor(
                    id="companies.search",
                    summary=(
                        "List and rank US public companies by annual revenue (min_revenue, "
                        "max_revenue, year, state, or company_name) from SEC XBRL Frames."
                    ),
                    input_model=RevenueScreenInput,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"companies.search"}

    def _sec_headers(self) -> dict[str, str]:
        contact = self._settings.contact_email or "public-research@pergamon.local"
        return {"User-Agent": f"{self._settings.user_agent_header} ({contact})"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "companies.search" and isinstance(options, RevenueScreenInput):
            return await self._search(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _load_tickers(self) -> dict[str, str]:
        async def build() -> dict[str, str]:
            result = await self._http.get(
                _TICKERS_URL,
                allowed_hosts=_ALLOWED_HOSTS,
                headers=self._sec_headers(),
                timeout_seconds=_TIMEOUT_SECONDS,
            )
            if result.status_code != 200:
                return {}
            try:
                raw = result.json()
            except UpstreamError:
                return {}
            if not isinstance(raw, dict):
                return {}
            return await asyncio.to_thread(_parse_tickers, raw)

        return await asyncio.shield(self._memory.remember("tickers", build))

    async def _load_year(self, year: int) -> _YearSnapshot:
        async def build() -> _YearSnapshot:
            tags = [*_PRIMARY_TAGS, *_FALLBACK_TAGS]
            urls = [f"{_FRAMES_BASE}/{tag}/USD/CY{year}.json" for tag in tags]
            responses = await asyncio.gather(
                *(
                    self._http.get(
                        url,
                        allowed_hosts=_ALLOWED_HOSTS,
                        headers=self._sec_headers(),
                        timeout_seconds=_TIMEOUT_SECONDS,
                    )
                    for url in urls
                )
            )
            frames: list[tuple[str, list[dict[str, JsonValue]]]] = []
            source_urls: list[str] = []
            last_error: UpstreamError | None = None

            for tag, response in zip(tags, responses, strict=True):
                if response.status_code == 404 and tag in _FALLBACK_TAGS:
                    continue
                if response.status_code == 404 and frames:
                    continue
                try:
                    ensure_success(response, provider=self.provider_id)
                    parsed = await asyncio.to_thread(_parse_frame, response.json(), tag=tag)
                except UpstreamError as exc:
                    last_error = exc
                    if tag in _FALLBACK_TAGS and frames:
                        continue
                    if tag in _PRIMARY_TAGS:
                        raise
                    continue
                frames.append((tag, parsed))
                source_urls.append(response.url)

            if not frames:
                raise last_error or UpstreamError(
                    f"SEC EDGAR XBRL Frames returned no revenue data for CY{year}"
                )
            tickers = await self._load_tickers()
            if tickers:
                source_urls.append(_TICKERS_URL)
            return await asyncio.to_thread(_merge_frames, year, frames, tickers, source_urls)

        return await asyncio.shield(self._memory.remember(f"cy:{year}", build))

    async def _search(self, options: RevenueScreenInput) -> AdapterResult:
        snapshot = await self._load_year(options.year)
        query_words = (
            [word for word in re.findall(r"[a-z0-9]+", options.company_name.casefold()) if word]
            if options.company_name
            else []
        )

        def filter_rows() -> list[_RevenueRow]:
            matched: list[_RevenueRow] = []
            for row in snapshot.rows:
                if options.min_revenue is not None and row.revenue_usd < options.min_revenue:
                    continue
                if options.max_revenue is not None and row.revenue_usd > options.max_revenue:
                    continue
                if options.state is not None and row.state != options.state:
                    continue
                if query_words and not all(word in row.search_blob for word in query_words):
                    continue
                matched.append(row)
            if options.sort == "revenue_asc":
                matched.sort(key=lambda r: (r.revenue_usd, r.entity_name))
            elif options.sort == "name":
                matched.sort(key=lambda r: (r.entity_name.casefold(), -r.revenue_usd))
            return matched

        matched = await asyncio.to_thread(filter_rows)
        total = len(matched)
        window = matched[options.offset : options.offset + options.limit]
        end = options.offset + len(window)

        companies: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for rank, row in enumerate(window, options.offset + 1):
            filing_link = _filing_url(row.cik, row.accession)
            record: dict[str, JsonValue] = {
                "rank": rank,
                "cik": row.cik,
                "ticker": row.ticker,
                "company_name": row.entity_name,
                "revenue_usd": row.revenue_usd,
                "year": snapshot.year,
                "period_start": row.period_start,
                "period_end": row.period_end,
                "state": row.state,
                "location": row.location,
                "xbrl_tag": row.xbrl_tag,
                "accession_number": row.accession,
                "filing_url": filing_link,
            }
            cleaned: dict[str, JsonValue] = {k: v for k, v in record.items() if v is not None}
            companies.append(cleaned)
            identifiers = {"cik": row.cik}
            if row.ticker:
                identifiers["ticker"] = row.ticker
            primitives.append(
                Organization(
                    id=f"{self.provider_id}:{snapshot.year}:{row.cik}",
                    provider=self.provider_id,
                    title=row.entity_name,
                    name=row.entity_name,
                    url=filing_link,
                    summary=(
                        f"{row.entity_name} ({row.ticker or f'CIK {row.cik}'}) reported "
                        f"${row.revenue_usd:,} in annual revenue for CY{snapshot.year}."
                    ),
                    identifiers=identifiers,
                    attributes=cleaned,
                )
            )

        return AdapterResult(
            data={
                "year": snapshot.year,
                "tags_combined": list(snapshot.tags_loaded),
                "companies": cast(JsonValue, companies),
                "count": len(companies),
                "total": total,
                "total_filers_in_frame": len(snapshot.rows),
                "note": (
                    "Combines SEC XBRL annual USD frames for "
                    "RevenueFromContractWithCustomerExcludingAssessedTax and Revenues. "
                    "Banks, insurers, or foreign issuers reporting solely under alternative "
                    "top-line tags (such as InterestAndDividendIncomeOperating or IFRS) may "
                    "be absent from these GAAP revenue frames."
                ),
            },
            source_urls=list(snapshot.source_urls),
            page=Page(next_cursor=str(end) if end < total else None, total=total),
            primitives=primitives,
            license="U.S. Government public records; SEC fair-access terms apply",
            attribution="U.S. Securities and Exchange Commission (SEC EDGAR)",
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [SecRevenueScreensAdapter(settings, http)]
