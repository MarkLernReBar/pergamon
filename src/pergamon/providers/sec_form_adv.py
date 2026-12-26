"""SEC Form ADV investment adviser filings (AUM, firm type, registration, employees).

Reads the U.S. Securities and Exchange Commission's daily public IAPD Form ADV compilation
feed (``IA_FIRM_SEC_Feed_MM_DD_YYYY.xml.gz`` on ``reports.adviserinfo.sec.gov``, ~7.4 MB
compressed, ~24,000+ SEC-registered advisers and Exempt Reporting Advisers) with zero API keys.

Personal email fields are never requested or returned.
"""

from __future__ import annotations

import asyncio
import gzip
import io
import re
import sys
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, cast
from xml.parsers import expat

from defusedxml.common import (
    DefusedXmlException,
    DTDForbidden,
    EntitiesForbidden,
    ExternalReferenceForbidden,
)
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
_GZIP_READ_BYTES = 262_144

_WANTED_TAGS = frozenset(
    {
        "Firms",
        "Firm",
        "Info",
        "MainAddr",
        "Rgstn",
        "Filing",
        "WebAddr",
        "Item3A",
        "Item5A",
        "Item5F",
        "Item7B",
    }
)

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
    if not value:
        return None
    if value.isascii():
        text = value.strip()
        if not text:
            return None
        if "  " in text or "\n" in text or "\t" in text or "\r" in text:
            return " ".join(text.split())
        return text
    text = " ".join(value.split())
    return text or None


def _parse_int(value: str | None) -> int | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    if "," in text:
        text = text.replace(",", "")
    if text.isdigit():
        return int(text)
    try:
        return int(float(text))
    except ValueError:
        return None


def _is_social_host(host: str) -> bool:
    if host in _SOCIAL_HOSTS:
        return True
    dot = host.find(".")
    while dot != -1:
        host = host[dot + 1 :]
        if host in _SOCIAL_HOSTS:
            return True
        dot = host.find(".")
    return False


def _pick_primary_website(urls: list[str]) -> str | None:
    fallback: str | None = None
    for raw_url in urls:
        raw = _clean(raw_url)
        if not raw:
            continue
        candidate = raw if "://" in raw else f"https://{raw}"
        scheme_end = candidate.find("://")
        rest = candidate[scheme_end + 3 :]
        slash = rest.find("/")
        if slash != -1:
            rest = rest[:slash]
        query = rest.find("?")
        if query != -1:
            rest = rest[:query]
        frag = rest.find("#")
        if frag != -1:
            rest = rest[:frag]
        at = rest.rfind("@")
        if at != -1:
            rest = rest[at + 1 :]
        colon = rest.find(":")
        if colon != -1 and not rest.startswith("["):
            rest = rest[:colon]
        host = rest.lower()
        if host.startswith("www."):
            host = host[4:]
        if not host or _is_social_host(host):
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
    """Stream-parse the SEC Form ADV XML/gzip feed with C expat and strict DTD/entity guards."""
    parser = expat.ParserCreate()
    parser.buffer_text = True

    def _forbid_dtd(
        name: str, sysid: str | None, pubid: str | None, has_internal_subset: bool
    ) -> None:
        raise DTDForbidden(name, sysid, pubid)

    def _forbid_entity(
        entity_name: str,
        is_parameter_entity: bool,
        value: str | None,
        base: str | None,
        sysid: str | None,
        pubid: str | None,
        notation_name: str | None,
    ) -> None:
        raise EntitiesForbidden(entity_name, value, base, sysid, pubid, notation_name)

    def _forbid_unparsed(
        entity_name: str,
        base: str | None,
        sysid: str | None,
        pubid: str | None,
        notation_name: str,
    ) -> None:
        raise EntitiesForbidden(entity_name, None, base, sysid, pubid, notation_name)

    def _forbid_notation(
        notation_name: str,
        base: str | None,
        sysid: str | None,
        pubid: str | None,
    ) -> None:
        raise DTDForbidden(notation_name, sysid, pubid)

    def _forbid_external(
        context: str,
        base: str | None,
        sysid: str | None,
        pubid: str | None,
    ) -> int:
        raise ExternalReferenceForbidden(context, base, sysid, pubid)

    parser.StartDoctypeDeclHandler = _forbid_dtd
    parser.EntityDeclHandler = _forbid_entity
    parser.UnparsedEntityDeclHandler = _forbid_unparsed
    parser.NotationDeclHandler = _forbid_notation
    parser.ExternalEntityRefHandler = _forbid_external

    generated_on: str | None = None
    saw_root = False
    saw_firms = False
    has_firm = False
    seen_info = False
    seen_addr = False
    seen_rgstn = False
    seen_filing = False
    seen_item3a = False
    seen_item5a = False
    seen_item5f = False
    seen_item7b = False

    crd: str | None = None
    sec_num: str | None = None
    bus_nm: str | None = None
    legal_nm: str | None = None
    city: str | None = None
    state: str | None = None
    country: str | None = None
    phone: str | None = None
    firm_type: str | None = None
    reg_status: str | None = None
    filing_date: str | None = None
    legal_form: str | None = None
    employees: int | None = None
    aum: int | None = None
    disc_aum: int | None = None
    accounts: int | None = None
    private_funds = False

    urls: list[str] = []
    webaddr_buf: list[str] = []
    records: list[_AdviserRecord] = []

    intern = sys.intern
    clean = _clean
    parse_int = _parse_int
    wanted = _WANTED_TAGS
    append_record = records.append

    def _flush_firm() -> None:
        nonlocal has_firm
        if not has_firm:
            return
        has_firm = False
        firm_name = bus_nm or legal_nm
        if not crd or not firm_name:
            return
        blob = " ".join(part for part in (firm_name, legal_nm, crd, sec_num) if part).casefold()
        append_record(
            _AdviserRecord(
                crd_number=crd,
                sec_number=sec_num,
                firm_name=firm_name,
                legal_name=legal_nm,
                search_blob=blob,
                city=city,
                state=intern(state) if state else None,
                country=intern(country) if country else None,
                phone=phone,
                registration_status=intern(reg_status) if reg_status else None,
                sec_registered=(firm_type or "").casefold() == "registered",
                firm_type=intern(firm_type) if firm_type else None,
                legal_form=intern(legal_form) if legal_form else None,
                aum=aum,
                discretionary_aum=disc_aum,
                account_count=accounts,
                employees=employees,
                advises_private_funds=private_funds,
                filing_date=intern(filing_date) if filing_date else None,
                website=_pick_primary_website(urls) if urls else None,
            )
        )

    def _end_webaddr(name: str) -> None:
        if name == "WebAddr":
            if webaddr_buf:
                urls.append("".join(webaddr_buf) if len(webaddr_buf) > 1 else webaddr_buf[0])
                webaddr_buf.clear()
            parser.CharacterDataHandler = None
            parser.EndElementHandler = None

    def _start_elem(name: str, attrs: dict[str, str]) -> None:
        nonlocal saw_root, saw_firms, generated_on, has_firm
        nonlocal seen_info, seen_addr, seen_rgstn, seen_filing
        nonlocal seen_item3a, seen_item5a, seen_item5f, seen_item7b
        nonlocal crd, sec_num, bus_nm, legal_nm, city, state, country, phone
        nonlocal firm_type, reg_status, filing_date, legal_form
        nonlocal employees, aum, disc_aum, accounts, private_funds

        if not saw_root:
            saw_root = True
            if name != "IAPDFirmSECReport":
                raise UpstreamError(f"SEC Form ADV feed returned unexpected XML root: {name}")
            generated_on = clean(attrs.get("GenOn"))
            return

        if name not in wanted:
            return

        if name == "Firm":
            if not saw_firms:
                return
            if has_firm:
                _flush_firm()
            has_firm = True
            seen_info = seen_addr = seen_rgstn = seen_filing = False
            seen_item3a = seen_item5a = seen_item5f = seen_item7b = False
            crd = sec_num = bus_nm = legal_nm = None
            city = state = country = phone = None
            firm_type = reg_status = filing_date = legal_form = None
            employees = aum = disc_aum = accounts = None
            private_funds = False
            urls.clear()
            return

        if name == "Firms":
            saw_firms = True
            return

        if not has_firm:
            return

        if name == "Info" and not seen_info:
            seen_info = True
            crd = clean(attrs.get("FirmCrdNb"))
            bus_nm = clean(attrs.get("BusNm"))
            legal_nm = clean(attrs.get("LegalNm"))
            sec_num = clean(attrs.get("SECNb"))
        elif name == "MainAddr" and not seen_addr:
            seen_addr = True
            city = clean(attrs.get("City"))
            raw_state = clean(attrs.get("State"))
            state = raw_state.upper() if raw_state else None
            country = clean(attrs.get("Cntry"))
            phone = clean(attrs.get("PhNb"))
        elif name == "Rgstn" and not seen_rgstn:
            seen_rgstn = True
            firm_type = clean(attrs.get("FirmType"))
            reg_status = clean(attrs.get("St"))
        elif name == "Filing" and not seen_filing:
            seen_filing = True
            filing_date = clean(attrs.get("Dt"))
        elif name == "WebAddr":
            webaddr_buf.clear()
            parser.CharacterDataHandler = webaddr_buf.append
            parser.EndElementHandler = _end_webaddr
        elif name == "Item3A" and not seen_item3a:
            seen_item3a = True
            legal_form = clean(attrs.get("OrgFormNm"))
        elif name == "Item5A" and not seen_item5a:
            seen_item5a = True
            employees = parse_int(attrs.get("TtlEmp"))
        elif name == "Item5F" and not seen_item5f:
            seen_item5f = True
            aum = parse_int(attrs.get("Q5F2C"))
            disc_aum = parse_int(attrs.get("Q5F2A"))
            accounts = parse_int(attrs.get("Q5F2F"))
        elif name == "Item7B" and not seen_item7b:
            seen_item7b = True
            private_funds = attrs.get("Q7B") == "Y"

    parser.StartElementHandler = _start_elem

    try:
        if content[:2] == b"\x1f\x8b":
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(content)) as gz:
                    while True:
                        chunk = gz.read(_GZIP_READ_BYTES)
                        if not chunk:
                            break
                        parser.Parse(chunk, False)
                    parser.Parse(b"", True)
            except (OSError, EOFError, zlib.error) as exc:
                raise UpstreamError(
                    "SEC Form ADV feed gzip stream could not be decompressed."
                ) from exc
        else:
            for offset in range(0, len(content), _GZIP_READ_BYTES):
                parser.Parse(content[offset : offset + _GZIP_READ_BYTES], False)
            parser.Parse(b"", True)
    except (expat.ExpatError, DefusedXmlException) as exc:
        raise UpstreamError("SEC Form ADV feed did not return readable XML.") from exc

    _flush_firm()

    if not saw_root:
        raise UpstreamError("SEC Form ADV feed did not return readable XML.")
    if not saw_firms:
        raise UpstreamError("SEC Form ADV XML report is missing the Firms container.")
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
        self._inflight: asyncio.Task[_AdvCatalog] | None = None
        super().__init__()

    def _clear_inflight(self, task: asyncio.Task[_AdvCatalog]) -> None:
        if self._inflight is task:
            self._inflight = None
        if not task.cancelled():
            task.exception()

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

    async def _build_catalog(self) -> _AdvCatalog:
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

    async def _load_catalog(self) -> _AdvCatalog:
        task = self._inflight
        if task is None or task.done():
            task = asyncio.create_task(
                self._memory.remember("sec-form-adv-catalog", self._build_catalog)
            )
            self._inflight = task
            task.add_done_callback(self._clear_inflight)
        return await asyncio.shield(task)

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
