"""State-licensed asbestos abatement contractors from official zero-key state registers.

Reads four live public US state asbestos contractor registries with zero API keys:

- **California (`CA`)** — Cal/OSHA Asbestos Contractors' Registration Unit (`dir.ca.gov`,
  active registered contractors with registration #, CSLB #, city, expiration date, phone).
- **Washington (`WA`)** — Washington Dept. of Labor & Industries (`lni.wa.gov`, certified
  asbestos contractors with UBI #, address, certification #, expiration date, phone).
- **Illinois (`IL`)** — Illinois Dept. of Public Health (`illinois-edp.data.socrata.com`,
  dataset `kt5u-9dcu`, licensed contractors with contractor ID, address, expiration date, phone).
- **Delaware (`DE`)** — Delaware OMB / DNREC (`data.delaware.gov`, dataset `f677-ahd9`,
  certified asbestos abatement vendors with cert #, cert class, address, expiration date, phone).

All four lists total ~720 contractors (<500 KB raw) and are parsed in a worker thread into
compact tuples cached for 24 hours. Personal email fields are never requested or returned.
"""

from __future__ import annotations

import asyncio
import html
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.utils import as_list, as_object

CA_HOST = "www.dir.ca.gov"
WA_HOST = "www.lni.wa.gov"
IL_HOST = "illinois-edp.data.socrata.com"
DE_HOST = "data.delaware.gov"
_ALLOWED_HOSTS = (CA_HOST, WA_HOST, IL_HOST, DE_HOST)

CA_URL = f"https://{CA_HOST}/databases/doshacru/acrulist.asp"
WA_URL = f"https://{WA_HOST}/licensing-permits/other-licenses-permits/asbestos-certification"
IL_URL = f"https://{IL_HOST}/resource/kt5u-9dcu.json"
DE_URL = f"https://{DE_HOST}/resource/f677-ahd9.json"

_CACHE_TTL_SECONDS = 86_400.0
_TIMEOUT_SECONDS = 30.0
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")

AsbestosState = Literal["CA", "WA", "IL", "DE"]
_STATE_ALIASES: dict[str, AsbestosState] = {
    "CA": "CA",
    "CALIFORNIA": "CA",
    "WA": "WA",
    "WASHINGTON": "WA",
    "IL": "IL",
    "ILLINOIS": "IL",
    "DE": "DE",
    "DELAWARE": "DE",
}
_ALL_STATES: tuple[AsbestosState, ...] = ("CA", "WA", "IL", "DE")


def _clean(value: object) -> str | None:
    if value is None:
        return None
    text = html.unescape(str(value)).replace("\xa0", " ").replace("\u200b", "")
    text = _EMAIL_RE.sub("", text)
    text = " ".join(text.split())
    if not text or text.upper() in ("NA", "N/A", "NONE"):
        return None
    return text


def _iso_date(raw: str | None) -> str | None:
    text = _clean(raw)
    if not text:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}", text):
        return text[:10]
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if m:
        return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    return text


def _format_phone(raw: str | None) -> str | None:
    text = _clean(raw)
    if not text:
        return None
    digits = re.sub(r"\D", "", text)
    if len(digits) == 10:
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"{digits[1:4]}-{digits[4:7]}-{digits[7:]}"
    return text


@dataclass(frozen=True, slots=True)
class _Contractor:
    licensing_state: AsbestosState
    agency: str
    company_name: str
    search_blob: str
    license_number: str
    secondary_id: str | None
    license_type: str | None
    address: str | None
    city: str | None
    address_state: str | None
    zip_code: str | None
    phone: str | None
    expiration_date: str | None
    restrictions: str | None
    source_url: str


class AsbestosContractorSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: AsbestosState | None = Field(
        default=None,
        description=(
            "Licensing state register to query: CA (California), WA (Washington), "
            "IL (Illinois), or DE (Delaware). Leave blank to search all four."
        ),
    )
    company_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Optional contractor or company name keywords.",
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="Optional city substring filter.",
    )
    license_number: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="Optional registration, certification, CSLB, or UBI number.",
    )
    active_only: bool = Field(
        default=False,
        description="When true, exclude records whose published expiration date is in the past.",
    )
    limit: int = Field(
        default=20,
        ge=1,
        le=100,
        description="Maximum contractors to return.",
    )
    offset: int = Field(
        default=0,
        ge=0,
        le=10_000,
        description="Contractors to skip for paging.",
    )

    @field_validator("state", mode="before")
    @classmethod
    def _normalize_state(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            key = " ".join(value.strip().upper().split())
            if key in _STATE_ALIASES:
                return _STATE_ALIASES[key]
        return value


class _TableExtractor(HTMLParser):
    """Extract all HTML tables as lists of rows of cell text lines."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[list[str]]]] = []
        self._table: list[list[list[str]]] | None = None
        self._row: list[list[str]] | None = None
        self._cell: list[str] | None = None
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table" and self._table is None:
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
            self._buf = []
        elif tag in ("br", "p", "div") and self._cell is not None:
            self._flush_line()

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._flush_line()
            self._row.append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None and self._table is not None:
            if self._row:
                self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            self.tables.append(self._table)
            self._table = None
        elif tag in ("p", "div") and self._cell is not None:
            self._flush_line()

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._buf.append(data)

    def _flush_line(self) -> None:
        if self._cell is None:
            return
        line = " ".join("".join(self._buf).replace("\xa0", " ").replace("\u200b", "").split())
        if line:
            self._cell.append(line)
        self._buf = []


def _parse_california(document: str) -> tuple[_Contractor, ...]:
    extractor = _TableExtractor()
    extractor.feed(document)
    target_table = None
    for table in extractor.tables:
        if not table:
            continue
        header_text = " ".join(" ".join(cell) for cell in table[0]).casefold()
        if "reg #" in header_text and "cslb #" in header_text:
            target_table = table
            break
    if target_table is None:
        raise UpstreamError("Cal/OSHA did not return the expected asbestos registrants table")

    contractors: list[_Contractor] = []
    for row in target_table[1:]:
        if len(row) < 7:
            continue
        reg_no = _clean(" ".join(row[0]))
        cslb_no = _clean(" ".join(row[1]))
        name = _clean(" ".join(row[2]))
        restrictions = _clean(" ".join(row[3]))
        location = _clean(" ".join(row[4]))
        expires = _iso_date(" ".join(row[5]))
        phone = _format_phone(" ".join(row[6]))
        if not name or not reg_no:
            continue
        city: str | None = location
        addr_state: str | None = "CA"
        if location:
            m = re.match(r"^(.*?)\s+([A-Z]{2})$", location)
            if m:
                city = m.group(1).strip(" ,")
                addr_state = m.group(2)
        blob = f"{name} {city or ''} {reg_no} {cslb_no or ''}".casefold()
        contractors.append(
            _Contractor(
                licensing_state="CA",
                agency="Cal/OSHA Asbestos Contractors' Registration Unit",
                company_name=name,
                search_blob=blob,
                license_number=reg_no,
                secondary_id=f"CSLB {cslb_no}" if cslb_no else None,
                license_type="Cal/OSHA Registered Asbestos Contractor",
                address=None,
                city=city,
                address_state=addr_state,
                zip_code=None,
                phone=phone,
                expiration_date=expires,
                restrictions=restrictions,
                source_url=CA_URL,
            )
        )
    if not contractors:
        raise UpstreamError("Cal/OSHA returned zero asbestos registrants")
    return tuple(contractors)


def _parse_washington(document: str) -> tuple[_Contractor, ...]:
    extractor = _TableExtractor()
    extractor.feed(document)
    target_table = None
    for table in extractor.tables:
        if not table:
            continue
        header_text = " ".join(" ".join(cell) for cell in table[0]).casefold()
        if "contractor name" in header_text and "certification number" in header_text:
            target_table = table
            break
    if target_table is None:
        raise UpstreamError("Washington L&I did not return the expected asbestos contractors table")

    contractors: list[_Contractor] = []
    for row in target_table[1:]:
        if len(row) < 3:
            continue
        col0 = row[0]
        col1 = row[1]
        col2 = row[2]
        if not col0:
            continue
        name = _clean(col0[0])
        if not name:
            continue
        ubi: str | None = None
        street_parts: list[str] = []
        city: str | None = None
        addr_state: str | None = None
        zip_code: str | None = None
        for line in col0[1:]:
            if m_ubi := re.search(r"UBI:\s*([0-9A-Za-z-]+)", line, re.I):
                ubi = m_ubi.group(1)
                continue
            if line.upper() == "UBI:":
                continue
            if ubi is None and re.fullmatch(r"\d{9}", line):
                ubi = line
                continue
            if m_csz := re.match(r"^([^,]+),\s*([A-Z]{2})\s+(\d{5})(?:-\d{4}|\d{4})?$", line):
                city = m_csz.group(1).strip()
                addr_state = m_csz.group(2)
                zip_code = m_csz.group(3)
            else:
                cleaned_line = _clean(line)
                if cleaned_line:
                    street_parts.append(cleaned_line)

        phone: str | None = None
        for line in col1:
            if "@" in line:
                continue
            if m_ph := re.search(r"\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}", line):
                phone = _format_phone(m_ph.group(0))
                break

        cert_no: str | None = None
        expires: str | None = None
        for line in col2:
            if m_exp := re.search(r"\d{1,2}/\d{1,2}/\d{4}", line):
                expires = _iso_date(m_exp.group(0))
            elif cleaned_cert := _clean(line):
                cert_no = cert_no or cleaned_cert
        if not cert_no:
            continue

        address = ", ".join(street_parts) or None
        blob = f"{name} {city or ''} {cert_no} {ubi or ''}".casefold()
        contractors.append(
            _Contractor(
                licensing_state="WA",
                agency="Washington Department of Labor & Industries",
                company_name=name,
                search_blob=blob,
                license_number=cert_no,
                secondary_id=f"UBI {ubi}" if ubi else None,
                license_type="WA L&I Certified Asbestos Contractor",
                address=address,
                city=city,
                address_state=addr_state or "WA",
                zip_code=zip_code,
                phone=phone,
                expiration_date=expires,
                restrictions=None,
                source_url=WA_URL,
            )
        )
    if not contractors:
        raise UpstreamError("Washington L&I returned zero certified asbestos contractors")
    return tuple(contractors)


def _parse_illinois(raw: JsonValue) -> tuple[_Contractor, ...]:
    if not isinstance(raw, list):
        raise UpstreamError("Illinois IDPH did not return a JSON list")
    contractors: list[_Contractor] = []
    for item in as_list(raw):
        row = as_object(item, context="Illinois IDPH asbestos row")
        name = _clean(row.get("contractor_name"))
        lic = _clean(row.get("contractor_id_numb"))
        if not name or not lic:
            continue
        city = _clean(row.get("city"))
        addr_state = _clean(row.get("state"))
        zip_code = _clean(row.get("zip"))
        blob = f"{name} {city or ''} {lic}".casefold()
        contractors.append(
            _Contractor(
                licensing_state="IL",
                agency="Illinois Department of Public Health (IDPH)",
                company_name=name,
                search_blob=blob,
                license_number=lic,
                secondary_id=None,
                license_type="IDPH Licensed Asbestos Abatement Contractor",
                address=_clean(row.get("address")),
                city=city,
                address_state=addr_state,
                zip_code=zip_code[:5] if zip_code and len(zip_code) >= 5 else zip_code,
                phone=_format_phone(_clean(row.get("phone"))),
                expiration_date=_iso_date(_clean(row.get("cert_expiration_date"))),
                restrictions=None,
                source_url="https://illinois-edp.data.socrata.com/d/kt5u-9dcu",
            )
        )
    if not contractors:
        raise UpstreamError("Illinois IDPH returned zero asbestos contractors")
    return tuple(contractors)


def _parse_delaware(raw: JsonValue) -> tuple[_Contractor, ...]:
    if not isinstance(raw, list):
        raise UpstreamError("Delaware OMB did not return a JSON list")
    contractors: list[_Contractor] = []
    for item in as_list(raw):
        row = as_object(item, context="Delaware asbestos row")
        name = _clean(row.get("name"))
        lic = _clean(row.get("certno"))
        if not name or not lic:
            continue
        city = _clean(row.get("city"))
        addr_state = _clean(row.get("state"))
        raw_zip = _clean(row.get("zipcode"))
        zip_code = raw_zip.zfill(5)[:5] if raw_zip and raw_zip.isdigit() else raw_zip
        cert_type = _clean(row.get("certtype"))
        blob = f"{name} {city or ''} {lic} {cert_type or ''}".casefold()
        contractors.append(
            _Contractor(
                licensing_state="DE",
                agency="Delaware Office of Management and Budget",
                company_name=name,
                search_blob=blob,
                license_number=lic,
                secondary_id=None,
                license_type=cert_type or "Delaware Certified Asbestos Vendor",
                address=_clean(row.get("address1")),
                city=city,
                address_state=addr_state,
                zip_code=zip_code,
                phone=_format_phone(_clean(row.get("phone1"))),
                expiration_date=_iso_date(_clean(row.get("expdate"))),
                restrictions=None,
                source_url="https://data.delaware.gov/d/f677-ahd9",
            )
        )
    if not contractors:
        raise UpstreamError("Delaware OMB returned zero asbestos vendors")
    return tuple(contractors)


class AsbestosContractorsAdapter(SourceAdapter):
    provider_id = "asbestos-contractors"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        self._memory = Memory(ttl_seconds=_CACHE_TTL_SECONDS)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="State Licensed Asbestos Contractors (CA, WA, IL, DE)",
            description=(
                "Search licensed and certified asbestos abatement contractors across official "
                "public state lists in California (Cal/OSHA), Washington (L&I), Illinois "
                "(IDPH), and Delaware (OMB), with certification numbers, expiration dates, "
                "locations, and business phone numbers."
            ),
            homepage=CA_URL,
            license="Public state licensing records (CA, WA, IL, DE).",
            attribution=(
                "Cal/OSHA; Washington Dept. of Labor & Industries; Illinois Dept. of Public "
                "Health; Delaware Office of Management and Budget"
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="contractors.search",
                    summary=(
                        "List and search licensed asbestos abatement contractors by state "
                        "(CA, WA, IL, DE), company name, city, or license number."
                    ),
                    input_model=AsbestosContractorSearchInput,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"contractors.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "contractors.search" and isinstance(
            options, AsbestosContractorSearchInput
        ):
            return await self._search(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _load_state(self, state: AsbestosState) -> tuple[tuple[_Contractor, ...], str]:
        async def build() -> tuple[tuple[_Contractor, ...], str]:
            if state == "CA":
                res = await self._http.get(
                    CA_URL, allowed_hosts=_ALLOWED_HOSTS, timeout_seconds=_TIMEOUT_SECONDS
                )
                ensure_success(res, provider=self.provider_id)
                return await asyncio.to_thread(_parse_california, res.text), res.url
            if state == "WA":
                res = await self._http.get(
                    WA_URL, allowed_hosts=_ALLOWED_HOSTS, timeout_seconds=_TIMEOUT_SECONDS
                )
                ensure_success(res, provider=self.provider_id)
                return await asyncio.to_thread(_parse_washington, res.text), res.url
            if state == "IL":
                res = await self._http.get(
                    IL_URL,
                    allowed_hosts=_ALLOWED_HOSTS,
                    params={
                        "$select": (
                            "contractor_id_numb,contractor_name,address,city,state,zip,"
                            "cert_expiration_date,phone"
                        ),
                        "$limit": 5000,
                    },
                    timeout_seconds=_TIMEOUT_SECONDS,
                )
                ensure_success(res, provider=self.provider_id)
                return await asyncio.to_thread(_parse_illinois, res.json()), res.url
            res = await self._http.get(
                DE_URL,
                allowed_hosts=_ALLOWED_HOSTS,
                params={"$limit": 5000},
                timeout_seconds=_TIMEOUT_SECONDS,
            )
            ensure_success(res, provider=self.provider_id)
            return await asyncio.to_thread(_parse_delaware, res.json()), res.url

        return await asyncio.shield(self._memory.remember(state, build))

    async def _search(self, options: AsbestosContractorSearchInput) -> AdapterResult:
        target_states: tuple[AsbestosState, ...] = (
            (options.state,) if options.state else _ALL_STATES
        )
        loaded = await asyncio.gather(
            *(self._load_state(st) for st in target_states),
            return_exceptions=len(target_states) > 1,
        )

        rows: list[_Contractor] = []
        source_urls: list[str] = []
        state_errors: dict[str, str] = {}
        first_error: Exception | None = None

        for st, outcome in zip(target_states, loaded, strict=True):
            if isinstance(outcome, BaseException):
                if isinstance(outcome, Exception):
                    first_error = first_error or outcome
                    state_errors[st] = str(outcome)
                continue
            contractors, url = outcome
            rows.extend(contractors)
            source_urls.append(url)

        if len(state_errors) == len(target_states) and first_error is not None:
            raise first_error

        today = datetime.now(UTC).date().isoformat()
        name_words = (
            [w for w in re.findall(r"[a-z0-9]+", options.company_name.casefold()) if w]
            if options.company_name
            else []
        )
        city_needle = options.city.casefold() if options.city else None
        lic_needle = options.license_number.casefold() if options.license_number else None

        matched: list[_Contractor] = []
        for item in rows:
            if options.active_only and item.expiration_date and item.expiration_date < today:
                continue
            if name_words and not all(w in item.search_blob for w in name_words):
                continue
            if city_needle and city_needle not in (item.city or "").casefold():
                continue
            if lic_needle and (
                lic_needle not in item.license_number.casefold()
                and lic_needle not in (item.secondary_id or "").casefold()
            ):
                continue
            matched.append(item)

        matched.sort(key=lambda c: (c.licensing_state, c.company_name.casefold(), c.license_number))
        total = len(matched)
        window = matched[options.offset : options.offset + options.limit]
        end = options.offset + len(window)

        contractors_out: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for item in window:
            record: dict[str, JsonValue] = {
                "licensing_state": item.licensing_state,
                "agency": item.agency,
                "company_name": item.company_name,
                "license_number": item.license_number,
                "secondary_id": item.secondary_id,
                "license_type": item.license_type,
                "address": item.address,
                "city": item.city,
                "state": item.address_state,
                "zip_code": item.zip_code,
                "phone": item.phone,
                "expiration_date": item.expiration_date,
                "restrictions": item.restrictions,
                "source_url": item.source_url,
            }
            cleaned: dict[str, JsonValue] = {k: v for k, v in record.items() if v is not None}
            contractors_out.append(cleaned)
            lic_label = item.license_type or "Licensed asbestos contractor"
            lic_id = f"{item.licensing_state}:{item.license_number}"
            primitives.append(
                Organization(
                    id=f"{self.provider_id}:{item.licensing_state}:{item.license_number}",
                    provider=self.provider_id,
                    title=item.company_name,
                    name=item.company_name,
                    industry="Environmental remediation",
                    url=item.source_url,
                    summary=(
                        f"{item.company_name} — {lic_label} "
                        f"#{item.license_number} ({item.licensing_state})."
                    ),
                    identifiers={"asbestos_license": lic_id},
                    attributes=cleaned,
                )
            )

        data: dict[str, JsonValue] = {
            "states_queried": list(target_states),
            "contractors": cast(JsonValue, contractors_out),
            "count": len(contractors_out),
            "total": total,
            "note": (
                "Reads official public asbestos contractor registers for California (Cal/OSHA), "
                "Washington (L&I), Illinois (IDPH), and Delaware (OMB). Other states (such as "
                "Texas, whose DSHS portal uses an interactive search session) are not read here."
            ),
        }
        if state_errors:
            data["state_errors"] = cast(JsonValue, state_errors)

        return AdapterResult(
            data=data,
            source_urls=list(dict.fromkeys(source_urls)),
            page=Page(next_cursor=str(end) if end < total else None, total=total),
            primitives=primitives,
            license="Public state licensing records (CA, WA, IL, DE).",
            attribution=(
                "Cal/OSHA; Washington Dept. of Labor & Industries; Illinois Dept. of Public "
                "Health; Delaware Office of Management and Budget"
            ),
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [AsbestosContractorsAdapter(http)]
