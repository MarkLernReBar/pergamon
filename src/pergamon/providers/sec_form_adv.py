"""SEC Form ADV investment adviser filings (AUM, firm type, registration, employees).

Reads the U.S. Securities and Exchange Commission's daily public IAPD Form ADV compilation
feed (``IA_FIRM_SEC_Feed_MM_DD_YYYY.xml.gz`` on ``reports.adviserinfo.sec.gov``, ~7.4 MB
compressed, ~24,000+ SEC-registered advisers and Exempt Reporting Advisers) with zero API keys.

Personal email fields are never requested or returned.
"""

from __future__ import annotations

import asyncio
import gzip
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, cast
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException
from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, free_memory

REPORTS_HOST = "reports.adviserinfo.sec.gov"
_ALLOWED_HOSTS = (REPORTS_HOST,)
_FEED_URL_TEMPLATE = (
    "https://reports.adviserinfo.sec.gov/reports/CompilationReports/"
    "IA_FIRM_SEC_Feed_{month:02d}_{day:02d}_{year:04d}.xml.gz"
)
IAPD_FIRM_SUMMARY_BASE = "https://adviserinfo.sec.gov/firm/summary/"

_CACHE_TTL_SECONDS = 86_400.0
_TIMEOUT_SECONDS = 45.0
_LOOKBACK_DAYS = 5

_TERRITORIES = {
    "puerto rico": "PR",
    "guam": "GU",
    "virgin islands": "VI",
    "us virgin islands": "VI",
    "american samoa": "AS",
    "northern mariana islands": "MP",
}
_VALID_STATES = STATE_CODES | frozenset(_TERRITORIES.values())

_SOCIAL_HOSTS = frozenset(
    {
        "facebook.com",
        "linkedin.com",
        "twitter.com",
        "x.com",
        "youtube.com",
        "youtu.be",
        "instagram.com",
        "tiktok.com",
        "vimeo.com",
        "spotify.com",
        "open.spotify.com",
        "spoti.fi",
        "soundcloud.com",
        "pandora.com",
        "apple.co",
        "podcasts.apple.com",
        "podbean.com",
        "weixin.qq.com",
        "mp.weixin.qq.com",
    }
)


def _normalize_state(value: str) -> str | None:
    cleaned = " ".join(re.findall(r"[a-z]+", value.casefold()))
    code = US_STATES.get(cleaned) or _TERRITORIES.get(cleaned) or cleaned.replace(" ", "").upper()
    return code if code in _VALID_STATES else None


def _clean(value: str | None) -> str | None:
    text = " ".join((value or "").split())
    return text or None


def _parse_int(value: str | None) -> int | None:
    text = (value or "").strip().replace(",", "")
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def _pick_primary_website(elem: Element | None) -> str | None:
    if elem is None:
        return None
    fallback: str | None = None
    for node in elem.iterfind("WebAddrs/WebAddr"):
        raw = _clean(node.text)
        if not raw:
            continue
        candidate = raw if "://" in raw else f"https://{raw}"
        host = (urlsplit(candidate).hostname or "").lower().removeprefix("www.")
        if not host:
            continue
        if any(host == social or host.endswith(f".{social}") for social in _SOCIAL_HOSTS):
            continue
        if fallback is None:
            fallback = candidate
            if host.count(".") == 1:
                return candidate
    return fallback


@dataclass(frozen=True, slots=True)
class _AdviserRecord:
    crd_number: str
    sec_number: str | None
    firm_name: str
    legal_name: str | None
    search_blob: str
    city: str | None
    state: str | None
    country: str | None
    phone: str | None
    registration_status: str | None
    sec_registered: bool
    firm_type: str | None
    legal_form: str | None
    aum: int | None
    discretionary_aum: int | None
    account_count: int | None
    employees: int | None
    advises_private_funds: bool
    filing_date: str | None
    website: str | None


@dataclass(frozen=True, slots=True)
class _AdvCatalog:
    advisers: tuple[_AdviserRecord, ...]
    generated_on: str | None
    feed_url: str


class SecFormAdvSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    company_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Investment adviser business or legal name (for example, 'Blackstone').",
    )
    crd_number: str | None = Field(
        default=None,
        pattern=r"^\d{1,10}$",
        description="Optional exact SEC/FINRA CRD number (for example, '165796').",
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="Optional US state or territory (two-letter code or full name, such as 'NY').",
    )
    firm_type: Literal["Registered", "ERA"] | None = Field(
        default=None,
        description=(
            "Optional adviser registration category: 'Registered' (SEC-registered RIA) or 'ERA' "
            "(Exempt Reporting Adviser, common for VC/PE funds)."
        ),
    )
    min_aum: int | None = Field(
        default=None,
        ge=0,
        le=100_000_000_000_000,
        description="Optional minimum Regulatory Assets Under Management (RAUM) in USD.",
    )
    limit: int = Field(
        default=20,
        ge=1,
        le=50,
        description="Maximum matching adviser records to return (1 to 50).",
    )

    @field_validator("state")
    @classmethod
    def _validate_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        code = _normalize_state(value)
        if not code:
            raise ValueError("Use a valid US state or territory, such as NY or New York.")
        return code

    @model_validator(mode="after")
    def _require_filter(self) -> SecFormAdvSearchInput:
        if not self.company_name and not self.crd_number and not self.state:
            raise ValueError("Provide at least one of company_name, crd_number, or state.")
        return self


def _parse_adv_xml(content: bytes, feed_url: str) -> _AdvCatalog:
    raw = content
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except OSError as exc:
            raise UpstreamError("SEC Form ADV feed gzip stream could not be decompressed.") from exc
    try:
        root = SafeET.fromstring(raw)
    except (ParseError, DefusedXmlException) as exc:
        raise UpstreamError("SEC Form ADV feed did not return readable XML.") from exc

    if root.tag != "IAPDFirmSECReport":
        raise UpstreamError(f"SEC Form ADV feed returned unexpected XML root: {root.tag}")

    generated_on = _clean(root.attrib.get("GenOn"))
    firms_node = root.find("Firms")
    if firms_node is None:
        raise UpstreamError("SEC Form ADV XML report is missing the Firms container.")

    records: list[_AdviserRecord] = []
    for firm in firms_node.iterfind("Firm"):
        info = firm.find("Info")
        if info is None:
            continue
        crd = _clean(info.attrib.get("FirmCrdNb"))
        bus_nm = _clean(info.attrib.get("BusNm"))
        legal_nm = _clean(info.attrib.get("LegalNm"))
        firm_name = bus_nm or legal_nm
        if not crd or not firm_name:
            continue

        sec_num = _clean(info.attrib.get("SECNb"))
        addr = firm.find("MainAddr")
        city = _clean(addr.attrib.get("City")) if addr is not None else None
        state = _clean(addr.attrib.get("State")) if addr is not None else None
        if state:
            state = state.upper()
        country = _clean(addr.attrib.get("Cntry")) if addr is not None else None
        phone = _clean(addr.attrib.get("PhNb")) if addr is not None else None

        rgstn = firm.find("Rgstn")
        firm_type = _clean(rgstn.attrib.get("FirmType")) if rgstn is not None else None
        reg_status = _clean(rgstn.attrib.get("St")) if rgstn is not None else None
        sec_registered = (firm_type or "").casefold() == "registered"

        filing = firm.find("Filing")
        filing_date = _clean(filing.attrib.get("Dt")) if filing is not None else None

        part1a = firm.find("FormInfo/Part1A")
        website = _pick_primary_website(part1a.find("Item1") if part1a is not None else None)
        item3a = part1a.find("Item3A") if part1a is not None else None
        legal_form = _clean(item3a.attrib.get("OrgFormNm")) if item3a is not None else None

        item5a = part1a.find("Item5A") if part1a is not None else None
        employees = _parse_int(item5a.attrib.get("TtlEmp")) if item5a is not None else None

        item5f = part1a.find("Item5F") if part1a is not None else None
        aum = _parse_int(item5f.attrib.get("Q5F2C")) if item5f is not None else None
        disc_aum = _parse_int(item5f.attrib.get("Q5F2A")) if item5f is not None else None
        accounts = _parse_int(item5f.attrib.get("Q5F2F")) if item5f is not None else None

        item7b = part1a.find("Item7B") if part1a is not None else None
        private_funds = bool(item7b is not None and item7b.attrib.get("Q7B") == "Y")

        blob = " ".join(part for part in (firm_name, legal_nm, crd, sec_num) if part).casefold()
        records.append(
            _AdviserRecord(
                crd_number=crd,
                sec_number=sec_num,
                firm_name=firm_name,
                legal_name=legal_nm,
                search_blob=blob,
                city=city,
                state=state,
                country=country,
                phone=phone,
                registration_status=reg_status,
                sec_registered=sec_registered,
                firm_type=firm_type,
                legal_form=legal_form,
                aum=aum,
                discretionary_aum=disc_aum,
                account_count=accounts,
                employees=employees,
                advises_private_funds=private_funds,
                filing_date=filing_date,
                website=website,
            )
        )

    if not records:
        raise UpstreamError("SEC Form ADV XML report contained zero readable adviser firms.")
    return _AdvCatalog(advisers=tuple(records), generated_on=generated_on, feed_url=feed_url)


class SecFormAdvAdapter(SourceAdapter):
    """Search SEC Form ADV registered investment advisers and exempt reporting advisers."""

    provider_id = "sec-form-adv"
    discovery_hosts = _ALLOWED_HOSTS

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self.settings = settings
        self.http = http
        self._memory = Memory(ttl_seconds=_CACHE_TTL_SECONDS)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="SEC Form ADV Investment Advisers (IAPD Compilation)",
            description=(
                "Search SEC investment advisers (RIAs) and Exempt Reporting Advisers "
                "(PE/VC funds) from the SEC IAPD Form ADV compilation for AUM, CRD/SEC numbers, "
                "status, private fund activity, and headcount."
            ),
            homepage="https://adviserinfo.sec.gov/compilation",
            license="U.S. Government public disclosure data (SEC / FINRA IAPD Form ADV).",
            attribution="U.S. Securities and Exchange Commission — Form ADV / IAPD",
            capabilities=(
                CapabilityDescriptor(
                    id="advisers.search",
                    input_model=SecFormAdvSearchInput,
                    summary=(
                        "Search SEC Form ADV investment advisers by adviser name, CRD number, "
                        "state, adviser type, or minimum assets under management (AUM)."
                    ),
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"advisers.search"}

    async def _load_catalog(self) -> _AdvCatalog:
        async def _build() -> _AdvCatalog:
            today = datetime.now(UTC).date()
            last_error: UpstreamError | None = None
            for delta in range(_LOOKBACK_DAYS):
                day = today - timedelta(days=delta)
                url = _FEED_URL_TEMPLATE.format(year=day.year, month=day.month, day=day.day)
                result = await self.http.get(
                    url,
                    allowed_hosts=_ALLOWED_HOSTS,
                    timeout_seconds=_TIMEOUT_SECONDS,
                )
                if result.status_code in {403, 404}:
                    last_error = UpstreamError(
                        f"SEC Form ADV compilation feed unavailable for {day.isoformat()} "
                        f"(HTTP {result.status_code}).",
                        upstream_status=result.status_code,
                    )
                    continue
                ensure_success(result, provider=self.provider_id)

                def _parse(data: bytes = result.content, src: str = result.url) -> _AdvCatalog:
                    catalog = _parse_adv_xml(data, src)
                    free_memory()
                    return catalog

                return await asyncio.to_thread(_parse)

            raise last_error or UpstreamError("No recent SEC Form ADV compilation feed was found.")

        return await self._memory.remember("sec-form-adv-catalog", _build)

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "advisers.search" or not isinstance(options, SecFormAdvSearchInput):
            raise UpstreamError("Expected advisers.search with SecFormAdvSearchInput.")

        catalog = await self._load_catalog()
        needle = options.company_name.casefold() if options.company_name else None

        matched: list[_AdviserRecord] = []
        for adv in catalog.advisers:
            if options.crd_number and adv.crd_number != options.crd_number:
                continue
            if options.state and adv.state != options.state:
                continue
            if options.firm_type and adv.firm_type != options.firm_type:
                continue
            if options.min_aum is not None and (adv.aum is None or adv.aum < options.min_aum):
                continue
            if needle and needle not in adv.search_blob:
                continue
            matched.append(adv)

        matched.sort(key=lambda r: (r.aum is not None, r.aum or -1), reverse=True)
        total_matches = len(matched)
        selected = matched[: options.limit]

        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for adv in selected:
            summary_url = f"{IAPD_FIRM_SUMMARY_BASE}{adv.crd_number}"
            hq = ", ".join(part for part in (adv.city, adv.state, adv.country) if part)
            records.append(
                {
                    "crd_number": adv.crd_number,
                    "sec_number": adv.sec_number,
                    "firm_name": adv.firm_name,
                    "legal_name": adv.legal_name,
                    "city": adv.city,
                    "state": adv.state,
                    "country": adv.country,
                    "phone": adv.phone,
                    "registration_status": adv.registration_status,
                    "sec_registered": adv.sec_registered,
                    "firm_type": adv.firm_type,
                    "legal_form": adv.legal_form,
                    "aum": adv.aum,
                    "discretionary_aum": adv.discretionary_aum,
                    "account_count": adv.account_count,
                    "employees": adv.employees,
                    "advises_private_funds": adv.advises_private_funds,
                    "filing_date": adv.filing_date,
                    "website": adv.website,
                    "source_url": summary_url,
                }
            )
            identifiers = {"crd_number": adv.crd_number}
            if adv.sec_number:
                identifiers["sec_number"] = adv.sec_number
            labels = ["statutory", "sec_form_adv"]
            if adv.firm_type:
                labels.append(adv.firm_type.casefold())
            if adv.advises_private_funds:
                labels.append("private_funds")
            primitives.append(
                Organization(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{adv.crd_number}",
                    title=adv.firm_name,
                    name=adv.firm_name,
                    legal_name=adv.legal_name,
                    headquarters=hq or None,
                    website=adv.website,
                    url=summary_url,
                    identifiers=identifiers,
                    labels=labels,
                    attributes={
                        "registration_status": adv.registration_status,
                        "sec_registered": adv.sec_registered,
                        "firm_type": adv.firm_type,
                        "legal_form": adv.legal_form,
                        "aum": adv.aum,
                        "discretionary_aum": adv.discretionary_aum,
                        "account_count": adv.account_count,
                        "employees": adv.employees,
                        "advises_private_funds": adv.advises_private_funds,
                        "filing_date": adv.filing_date,
                    },
                )
            )

        return AdapterResult(
            primitives=primitives,
            data={
                "query": options.company_name,
                "crd_number": options.crd_number,
                "state": options.state,
                "firm_type": options.firm_type,
                "generated_on": catalog.generated_on,
                "firms_indexed": len(catalog.advisers),
                "total_matches": total_matches,
                "returned_count": len(records),
                "note": (
                    "Covers SEC-registered investment advisers and SEC Exempt Reporting Advisers "
                    "(ERAs). State-only registered advisers are published in a separate feed. "
                    "ERAs do not file Part 1A Item 5F regulatory AUM."
                ),
                "advisers": cast(JsonValue, records),
            },
            source_urls=[catalog.feed_url],
            upstream_status=200,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [SecFormAdvAdapter(settings, http)]
