"""OSHA workplace safety inspections, citations, and penalties from DOL Open Data.

Reads the newest CSV chunk directly from the U.S. Department of Labor's daily public
``OSHA_inspection.zip`` and ``OSHA_violation.zip`` catalogs on ``data.dol.gov`` via HTTP
byte-range requests (zero API key, zero HTML scraping). Both archives store their CSV chunks
uncompressed with ``Accept-Ranges: bytes``, so reading only the ZIP central directory and the
latest chunk covers ~200,000+ recent inspections and ~300,000+ recent violations across all
US states without downloading the multi-gigabyte historical archive.

Personal email fields are never requested or returned.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
import struct
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, free_memory

DOL_DATA_HOST = "data.dol.gov"
_ALLOWED_HOSTS = (DOL_DATA_HOST,)
INSPECTION_ZIP_URL = "https://data.dol.gov/data-catalog/OSHA/inspection/OSHA_inspection.zip"
VIOLATION_ZIP_URL = "https://data.dol.gov/data-catalog/OSHA/violation/OSHA_violation.zip"
OSHA_DETAIL_BASE = "https://www.osha.gov/ords/imis/establishment.inspection_detail?id="

_RANGE_CHUNK_BYTES = 15_000_000
_TAIL_BYTES = 65_536
_TIMEOUT_SECONDS = 60.0
_CACHE_TTL_SECONDS = 86_400.0
_MAX_ENTRY_BYTES = 180_000_000

_TERRITORIES = {
    "puerto rico": "PR",
    "guam": "GU",
    "virgin islands": "VI",
    "us virgin islands": "VI",
    "american samoa": "AS",
    "northern mariana islands": "MP",
}
_VALID_STATES = STATE_CODES | frozenset(_TERRITORIES.values())

_INSPECTION_TYPES: dict[str, str] = {
    "A": "Accident",
    "B": "Complaint",
    "C": "Referral",
    "D": "Monitoring",
    "E": "Variance",
    "F": "Follow-Up",
    "G": "Unprogrammed Related",
    "H": "Planned",
    "I": "Programmed Related",
    "J": "Unprogrammed Other",
    "K": "Programmed Other",
    "L": "Other",
    "M": "Fatality/Catastrophe",
}


def _normalize_state(value: str) -> str | None:
    cleaned = " ".join(re.findall(r"[a-z]+", value.casefold()))
    code = US_STATES.get(cleaned) or _TERRITORIES.get(cleaned) or cleaned.replace(" ", "").upper()
    return code if code in _VALID_STATES else None


def _clean_date(raw: str | None) -> str | None:
    text = (raw or "").strip()
    if not text or text.lower() in {"nat", "nan", "none"}:
        return None
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    return match.group(1) if match else None


def _clean_text(raw: str | None) -> str | None:
    text = " ".join((raw or "").split())
    if not text or text.lower() in {"nan", "nat", "none"}:
        return None
    return text


def _parse_float(raw: str | None) -> float:
    text = (raw or "").strip()
    if not text or text.lower() in {"nan", "none"}:
        return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


@dataclass(frozen=True, slots=True)
class _ZipEntry:
    name: str
    method: int
    compressed_size: int
    uncompressed_size: int
    local_header_offset: int


@dataclass(frozen=True, slots=True)
class _InspectionRow:
    activity_nr: str
    establishment_name: str
    establishment_lower: str
    city: str | None
    state: str | None
    open_date: str | None
    case_status: str
    inspection_type: str | None
    naics_code: str | None
    total_current_penalty: float
    violation_count: int


@dataclass(frozen=True, slots=True)
class _OshaCatalog:
    inspections: tuple[_InspectionRow, ...]
    inspection_chunk: str
    violation_chunk: str
    total_inspections_indexed: int
    total_violations_indexed: int


class OshaViolationsSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    company_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Establishment or company name substring (for example, 'Tyson' or 'Tesla').",
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="Optional US state or territory (two-letter code or full name, such as 'NE').",
    )
    min_penalty: float | None = Field(
        default=None,
        ge=0.0,
        le=1_000_000_000.0,
        description="Optional minimum total current penalty in USD.",
    )
    violations_only: bool = Field(
        default=False,
        description="If true, return only inspections with at least one recorded violation.",
    )
    limit: int = Field(
        default=20,
        ge=1,
        le=50,
        description="Maximum matching inspection records to return (1 to 50).",
    )

    @field_validator("state")
    @classmethod
    def _validate_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        code = _normalize_state(value)
        if not code:
            raise ValueError("Use a valid US state or territory, such as NE or Nebraska.")
        return code

    @model_validator(mode="after")
    def _require_filter(self) -> OshaViolationsSearchInput:
        if not self.company_name and not self.state:
            raise ValueError("Provide at least one of company_name or state.")
        return self


def _parse_eocd(tail: bytes) -> tuple[int, int]:
    """Locate the ZIP End of Central Directory (and ZIP64 EOCD if present)."""
    idx = tail.rfind(b"PK\x05\x06")
    if idx == -1 or idx + 22 > len(tail):
        raise UpstreamError("DOL OSHA archive did not contain a readable ZIP directory.")
    cd_size, cd_offset = struct.unpack_from("<II", tail, idx + 12)
    if cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
        loc_idx = tail.rfind(b"PK\x06\x07", 0, idx)
        if loc_idx == -1 or loc_idx + 20 > len(tail):
            raise UpstreamError("DOL OSHA archive ZIP64 locator could not be read.")
        eocd64_idx = tail.rfind(b"PK\x06\x06", 0, loc_idx)
        if eocd64_idx == -1 or eocd64_idx + 56 > len(tail):
            raise UpstreamError("DOL OSHA archive ZIP64 directory could not be read.")
        cd_size, cd_offset = struct.unpack_from("<QQ", tail, eocd64_idx + 40)
    if cd_size <= 0 or cd_size > 2_000_000:
        raise UpstreamError("DOL OSHA archive central directory size is invalid.")
    return cd_size, cd_offset


def _parse_central_directory(cd: bytes) -> list[_ZipEntry]:
    pos = 0
    entries: list[_ZipEntry] = []
    while pos + 46 <= len(cd) and cd[pos : pos + 4] == b"PK\x01\x02":
        (method,) = struct.unpack_from("<H", cd, pos + 10)
        comp_size, uncomp_size, fn_len, ex_len, cm_len = struct.unpack_from("<IIHHH", cd, pos + 20)
        (local_off,) = struct.unpack_from("<I", cd, pos + 42)
        fn_start = pos + 46
        fn_end = fn_start + fn_len
        extra_end = fn_end + ex_len
        if extra_end + cm_len > len(cd):
            break
        name = cd[fn_start:fn_end].decode("utf-8", errors="replace")
        extra = cd[fn_end:extra_end]
        if comp_size == 0xFFFFFFFF or uncomp_size == 0xFFFFFFFF or local_off == 0xFFFFFFFF:
            ep = 0
            while ep + 4 <= len(extra):
                hid, hsz = struct.unpack_from("<HH", extra, ep)
                if hid == 1:
                    vp = ep + 4
                    if uncomp_size == 0xFFFFFFFF and vp + 8 <= ep + 4 + hsz:
                        (uncomp_size,) = struct.unpack_from("<Q", extra, vp)
                        vp += 8
                    if comp_size == 0xFFFFFFFF and vp + 8 <= ep + 4 + hsz:
                        (comp_size,) = struct.unpack_from("<Q", extra, vp)
                        vp += 8
                    if local_off == 0xFFFFFFFF and vp + 8 <= ep + 4 + hsz:
                        (local_off,) = struct.unpack_from("<Q", extra, vp)
                        vp += 8
                    break
                ep += 4 + hsz
        entries.append(
            _ZipEntry(
                name=name,
                method=method,
                compressed_size=comp_size,
                uncompressed_size=uncomp_size,
                local_header_offset=local_off,
            )
        )
        pos = extra_end + cm_len
    if not entries:
        raise UpstreamError("DOL OSHA ZIP archive contained no CSV entries.")
    return entries


def _decode_entry_bytes(raw: bytes, method: int) -> bytes:
    if method == 0:
        return raw
    if method == 8:
        try:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
        except zlib.error as exc:
            raise UpstreamError("DOL OSHA ZIP entry failed decompression.") from exc
    raise UpstreamError(f"Unsupported ZIP compression method in DOL OSHA archive: {method}")


def _parse_violations_csv(raw_bytes: bytes) -> tuple[dict[str, tuple[int, float]], int]:
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    fields = set(reader.fieldnames or ())
    if not {"ACTIVITY_NR", "CURRENT_PENALTY"} <= fields:
        raise UpstreamError("DOL OSHA violation CSV is missing required columns.")
    agg: dict[str, list[float]] = {}
    count = 0
    for row in reader:
        count += 1
        if (row.get("DELETE_FLAG") or "").strip():
            continue
        act = (row.get("ACTIVITY_NR") or "").strip()
        if not act:
            continue
        penalty = _parse_float(row.get("CURRENT_PENALTY"))
        bucket = agg.get(act)
        if bucket is None:
            agg[act] = [1.0, penalty]
        else:
            bucket[0] += 1.0
            bucket[1] += penalty
    return {k: (int(v[0]), round(v[1], 2)) for k, v in agg.items()}, count


def _parse_inspections_csv(
    raw_bytes: bytes,
    violations: dict[str, tuple[int, float]],
) -> tuple[_InspectionRow, ...]:
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    fields = set(reader.fieldnames or ())
    if not {"ACTIVITY_NR", "ESTAB_NAME", "SITE_STATE"} <= fields:
        raise UpstreamError("DOL OSHA inspection CSV is missing required columns.")
    rows: list[_InspectionRow] = []
    for row in reader:
        act = (row.get("ACTIVITY_NR") or "").strip()
        name = _clean_text(row.get("ESTAB_NAME"))
        if not act or not name:
            continue
        state = _clean_text(row.get("SITE_STATE"))
        if state:
            state = state.upper()[:2]
        city = _clean_text(row.get("SITE_CITY"))
        open_date = _clean_date(row.get("OPEN_DATE"))
        close_date = _clean_date(row.get("CLOSE_CASE_DATE"))
        case_status = "closed" if close_date else "open"
        raw_type = _clean_text(row.get("INSP_TYPE"))
        insp_type = _INSPECTION_TYPES.get(raw_type.upper(), raw_type) if raw_type else None
        naics_raw = _clean_text(row.get("NAICS_CODE"))
        naics_code = naics_raw if naics_raw and naics_raw != "000000" else None
        viol_count, total_pen = violations.get(act, (0, 0.0))
        rows.append(
            _InspectionRow(
                activity_nr=act,
                establishment_name=name,
                establishment_lower=name.casefold(),
                city=city,
                state=state,
                open_date=open_date,
                case_status=case_status,
                inspection_type=insp_type,
                naics_code=naics_code,
                total_current_penalty=total_pen,
                violation_count=viol_count,
            )
        )
    if not rows:
        raise UpstreamError("DOL OSHA inspection CSV contained no readable inspection rows.")
    return tuple(rows)


class OshaViolationsAdapter(SourceAdapter):
    """Search U.S. DOL OSHA workplace inspections, citations, and penalties."""

    provider_id = "osha-violations"
    discovery_hosts = _ALLOWED_HOSTS

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self.settings = settings
        self.http = http
        self._memory = Memory(ttl_seconds=_CACHE_TTL_SECONDS)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="OSHA Inspections & Violations (DOL Open Data)",
            description=(
                "Search U.S. Department of Labor OSHA workplace safety inspections, citation "
                "counts, and current penalties from the public DOL enforcement catalog."
            ),
            homepage="https://data.dol.gov/",
            license="U.S. Government public-domain open data (DOL / OSHA).",
            attribution="U.S. Department of Labor — Occupational Safety and Health Administration",
            capabilities=(
                CapabilityDescriptor(
                    id="inspections.search",
                    input_model=OshaViolationsSearchInput,
                    summary=(
                        "Search recent U.S. OSHA workplace inspections, violation counts, and "
                        "penalties by establishment or employer name and state."
                    ),
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"inspections.search"}

    async def _fetch_latest_zip_csv(self, url: str) -> tuple[str, bytes]:
        """Read the latest CSV entry from a remote ZIP using bounded HTTP Range requests."""
        probe = await self.http.get(
            url,
            allowed_hosts=_ALLOWED_HOSTS,
            headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"},
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(probe, provider=self.provider_id)
        content_range = probe.header("content-range") or ""
        range_match = re.fullmatch(r"bytes \d+-\d+/(\d+)", content_range)
        total_size = int(range_match.group(1)) if probe.status_code == 206 and range_match else 0

        if total_size > 0:
            tail_start = max(0, total_size - _TAIL_BYTES)
            tail_res = await self.http.get(
                url,
                allowed_hosts=_ALLOWED_HOSTS,
                headers={
                    "Range": f"bytes={tail_start}-{total_size - 1}",
                    "Accept-Encoding": "identity",
                },
                timeout_seconds=_TIMEOUT_SECONDS,
            )
            ensure_success(tail_res, provider=self.provider_id)
            cd_size, cd_offset = _parse_eocd(tail_res.content)
            cd_res = await self.http.get(
                url,
                allowed_hosts=_ALLOWED_HOSTS,
                headers={
                    "Range": f"bytes={cd_offset}-{cd_offset + cd_size - 1}",
                    "Accept-Encoding": "identity",
                },
                timeout_seconds=_TIMEOUT_SECONDS,
            )
            ensure_success(cd_res, provider=self.provider_id)
            entries = _parse_central_directory(cd_res.content)
            csv_entries = [e for e in entries if e.name.lower().endswith(".csv")]
            if not csv_entries:
                raise UpstreamError("DOL OSHA ZIP archive contained no CSV chunks.")
            entry = csv_entries[-1]
            if entry.compressed_size > _MAX_ENTRY_BYTES:
                raise UpstreamError(
                    f"DOL OSHA chunk {entry.name} ({entry.compressed_size:,} bytes) exceeds limit."
                )
            lh_res = await self.http.get(
                url,
                allowed_hosts=_ALLOWED_HOSTS,
                headers={
                    "Range": f"bytes={entry.local_header_offset}-{entry.local_header_offset + 255}",
                    "Accept-Encoding": "identity",
                },
                timeout_seconds=_TIMEOUT_SECONDS,
            )
            ensure_success(lh_res, provider=self.provider_id)
            if len(lh_res.content) < 30 or lh_res.content[:4] != b"PK\x03\x04":
                raise UpstreamError("DOL OSHA ZIP local file header could not be read.")
            lfn, lex = struct.unpack_from("<HH", lh_res.content, 26)
            data_start = entry.local_header_offset + 30 + lfn + lex
            chunks: list[bytes] = []
            pos = 0
            step = min(_RANGE_CHUNK_BYTES, self.settings.max_response_bytes)
            while pos < entry.compressed_size:
                end = min(entry.compressed_size, pos + step) - 1
                part = await self.http.get(
                    url,
                    allowed_hosts=_ALLOWED_HOSTS,
                    headers={
                        "Range": f"bytes={data_start + pos}-{data_start + end}",
                        "Accept-Encoding": "identity",
                    },
                    timeout_seconds=_TIMEOUT_SECONDS,
                )
                ensure_success(part, provider=self.provider_id)
                chunks.append(part.content)
                pos += step
            return entry.name, _decode_entry_bytes(b"".join(chunks), entry.method)

        # Fallback when server ignores Range and returns the whole ZIP in probe.content.
        buf = probe.content
        cd_size, cd_offset = _parse_eocd(buf[-_TAIL_BYTES:])
        entries = _parse_central_directory(buf[cd_offset : cd_offset + cd_size])
        csv_entries = [e for e in entries if e.name.lower().endswith(".csv")]
        if not csv_entries:
            raise UpstreamError("DOL OSHA ZIP archive contained no CSV chunks.")
        entry = csv_entries[-1]
        off = entry.local_header_offset
        if off + 30 > len(buf) or buf[off : off + 4] != b"PK\x03\x04":
            raise UpstreamError("DOL OSHA ZIP local file header could not be read.")
        lfn, lex = struct.unpack_from("<HH", buf, off + 26)
        data_start = off + 30 + lfn + lex
        raw = buf[data_start : data_start + entry.compressed_size]
        return entry.name, _decode_entry_bytes(raw, entry.method)

    async def _load_catalog(self) -> _OshaCatalog:
        async def _build() -> _OshaCatalog:
            (insp_name, insp_bytes), (viol_name, viol_bytes) = await asyncio.gather(
                self._fetch_latest_zip_csv(INSPECTION_ZIP_URL),
                self._fetch_latest_zip_csv(VIOLATION_ZIP_URL),
            )

            def _parse_all() -> _OshaCatalog:
                violations, viol_count = _parse_violations_csv(viol_bytes)
                inspections = _parse_inspections_csv(insp_bytes, violations)
                free_memory()
                return _OshaCatalog(
                    inspections=inspections,
                    inspection_chunk=insp_name,
                    violation_chunk=viol_name,
                    total_inspections_indexed=len(inspections),
                    total_violations_indexed=viol_count,
                )

            return await asyncio.to_thread(_parse_all)

        return await self._memory.remember("osha-catalog", _build)

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "inspections.search" or not isinstance(
            options, OshaViolationsSearchInput
        ):
            raise UpstreamError("Expected inspections.search with OshaViolationsSearchInput.")

        catalog = await self._load_catalog()
        needle = options.company_name.casefold() if options.company_name else None

        matched: list[_InspectionRow] = []
        for row in catalog.inspections:
            if options.state and row.state != options.state:
                continue
            if needle and needle not in row.establishment_lower:
                continue
            if options.violations_only and row.violation_count == 0:
                continue
            if options.min_penalty is not None and row.total_current_penalty < options.min_penalty:
                continue
            matched.append(row)

        matched.sort(
            key=lambda r: (r.total_current_penalty, r.violation_count, r.open_date or ""),
            reverse=True,
        )
        total_matches = len(matched)
        selected = matched[: options.limit]

        primitives: list[Primitive] = []
        records: list[dict[str, JsonValue]] = []
        for item in selected:
            detail_url = f"{OSHA_DETAIL_BASE}{item.activity_nr}"
            observed_at: datetime | None = None
            if item.open_date:
                try:
                    observed_at = datetime.strptime(item.open_date, "%Y-%m-%d").replace(tzinfo=UTC)
                except ValueError:
                    observed_at = None

            records.append(
                {
                    "activity_nr": item.activity_nr,
                    "establishment_name": item.establishment_name,
                    "city": item.city,
                    "state": item.state,
                    "open_date": item.open_date,
                    "case_status": item.case_status,
                    "inspection_type": item.inspection_type,
                    "total_current_penalty": item.total_current_penalty,
                    "violation_count": item.violation_count,
                    "naics_code": item.naics_code,
                    "source_url": detail_url,
                }
            )
            primitives.append(
                Observation(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{item.activity_nr}",
                    title=(
                        f"{item.establishment_name} — OSHA inspection {item.activity_nr} "
                        f"({item.violation_count} violations, ${item.total_current_penalty:,.2f})"
                    ),
                    metric="osha_current_penalty_usd",
                    value=item.total_current_penalty,
                    unit="USD",
                    observed_at=observed_at,
                    url=detail_url,
                    identifiers={"osha_activity_nr": item.activity_nr},
                    labels=[
                        "statutory",
                        "osha_inspection",
                        item.case_status,
                        *(["has_violations"] if item.violation_count else []),
                    ],
                    dimensions={
                        "establishment_name": item.establishment_name,
                        "city": item.city,
                        "state": item.state,
                        "open_date": item.open_date,
                        "case_status": item.case_status,
                        "inspection_type": item.inspection_type,
                        "violation_count": item.violation_count,
                        "naics_code": item.naics_code,
                    },
                )
            )

        return AdapterResult(
            primitives=primitives,
            data={
                "query": options.company_name,
                "state": options.state,
                "total_matches": total_matches,
                "returned_count": len(records),
                "inspection_chunk": catalog.inspection_chunk,
                "violation_chunk": catalog.violation_chunk,
                "inspections_indexed": catalog.total_inspections_indexed,
                "violations_indexed": catalog.total_violations_indexed,
                "note": (
                    "Covers the newest published chunk of DOL's daily OSHA inspection and "
                    "violation catalogs (~200k+ recent inspections and ~300k+ recent violations). "
                    "Older inspections or citations stored in earlier archive chunks may not "
                    "appear; zero results do not prove zero historical OSHA violations."
                ),
                "inspections": cast(JsonValue, records),
            },
            source_urls=[INSPECTION_ZIP_URL, VIOLATION_ZIP_URL],
            upstream_status=200,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [OshaViolationsAdapter(settings, http)]
