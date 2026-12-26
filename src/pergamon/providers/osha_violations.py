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
import sys
import time
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import PergamonError, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, free_memory

DOL_DATA_HOST = "data.dol.gov"
_ALLOWED_HOSTS = (DOL_DATA_HOST,)
INSPECTION_ZIP_URL = "https://data.dol.gov/data-catalog/OSHA/inspection/OSHA_inspection.zip"
VIOLATION_ZIP_URL = "https://data.dol.gov/data-catalog/OSHA/violation/OSHA_violation.zip"
OSHA_DETAIL_BASE = "https://www.osha.gov/ords/imis/establishment.inspection_detail?id="

_RANGE_CHUNK_BYTES = 12_000_000
_PARSE_SLICE_BYTES = 1_500_000
_GIL_YIELD_SECONDS = 0.0002
_TAIL_BYTES = 65_536
_TIMEOUT_SECONDS = 60.0
_CACHE_TTL_SECONDS = 86_400.0
_MAX_ENTRY_BYTES = 180_000_000

_NULL_TOKENS = frozenset({"", "nan", "NaN", "NAN", "nat", "NaT", "NAT", "none", "None", "NONE"})
_ZERO_PENALTY_BYTES = frozenset(
    {b"", b"0", b"0.0", b"0.00", b"nan", b"NaN", b"NAN", b"none", b"None", b"NONE"}
)
_ZERO_PENALTY_STRS = frozenset(
    {"", "0", "0.0", "0.00", "nan", "NaN", "NAN", "none", "None", "NONE"}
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
    if not raw:
        return None
    text = raw.strip()
    if len(text) < 10 or text[4] != "-" or text[7] != "-":
        return None
    date_part = text[:10]
    if date_part[:4].isdigit() and date_part[5:7].isdigit() and date_part[8:10].isdigit():
        return date_part
    return None


def _clean_date_cached(raw: str, cache: dict[str, str | None]) -> str | None:
    if raw in cache:
        return cache[raw]
    parsed = _clean_date(raw)
    result = sys.intern(parsed) if parsed is not None else None
    if len(cache) < 20_000:
        cache[raw] = result
    return result


def _clean_text(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if not text or text in _NULL_TOKENS:
        return None
    if "  " in text or "\n" in text or "\t" in text or "\r" in text or not text.isascii():
        text = " ".join(text.split())
        if not text or text.lower() in {"nan", "nat", "none"}:
            return None
    elif len(text) <= 4 and text.lower() in {"nan", "nat", "none"}:
        return None
    return text


@dataclass(frozen=True, slots=True)
class _ZipEntry:
    name: str
    method: int
    compressed_size: int
    uncompressed_size: int
    local_header_offset: int


@dataclass(frozen=True, slots=True)
class _ZipEntryLocation:
    entry: _ZipEntry
    data_start: int | None
    inline_bytes: bytes | None


@dataclass(frozen=True, slots=True)
class _ViolationCols:
    idx_act: int
    idx_pen: int
    idx_del: int
    max_split: int


@dataclass(frozen=True, slots=True)
class _InspectionCols:
    idx_act: int
    idx_name: int
    idx_state: int
    idx_city: int
    idx_open: int
    idx_close: int
    idx_type: int
    idx_naics: int


@dataclass(frozen=True, slots=True)
class _InspectionRow:
    activity_nr: str
    establishment_name: str
    establishment_lower: str | None
    city: str | None
    state: str | None
    open_date: str | None
    case_status: str
    inspection_type: str | None
    naics_code: str | None


@dataclass(frozen=True, slots=True)
class _OshaCatalog:
    inspections: tuple[_InspectionRow, ...]
    violations: dict[str, tuple[int, float]]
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


def _split_csv_header(raw_bytes: bytes) -> tuple[list[str], bytes]:
    nl = raw_bytes.find(b"\n")
    if nl == -1:
        header_line = raw_bytes.lstrip(b"\xef\xbb\xbf").rstrip(b"\r")
        body = b""
    else:
        header_line = raw_bytes[:nl].lstrip(b"\xef\xbb\xbf").rstrip(b"\r")
        body = raw_bytes[nl + 1 :]
    if not header_line:
        return [], body
    header_text = header_line.decode("utf-8", errors="replace")
    return next(csv.reader([header_text]), []), body


def _parse_violation_cols(header_cols: list[str]) -> _ViolationCols:
    col_idx = {name: i for i, name in enumerate(header_cols)}
    if "ACTIVITY_NR" not in col_idx or "CURRENT_PENALTY" not in col_idx:
        raise UpstreamError("DOL OSHA violation CSV is missing required columns.")
    idx_act = col_idx["ACTIVITY_NR"]
    idx_pen = col_idx["CURRENT_PENALTY"]
    idx_del = col_idx.get("DELETE_FLAG", -1)
    return _ViolationCols(
        idx_act=idx_act,
        idx_pen=idx_pen,
        idx_del=idx_del,
        max_split=max(idx_act, idx_pen, idx_del) + 1,
    )


def _parse_inspection_cols(header_cols: list[str]) -> _InspectionCols:
    col_idx = {name: i for i, name in enumerate(header_cols)}
    if not {"ACTIVITY_NR", "ESTAB_NAME", "SITE_STATE"} <= col_idx.keys():
        raise UpstreamError("DOL OSHA inspection CSV is missing required columns.")
    return _InspectionCols(
        idx_act=col_idx["ACTIVITY_NR"],
        idx_name=col_idx["ESTAB_NAME"],
        idx_state=col_idx["SITE_STATE"],
        idx_city=col_idx.get("SITE_CITY", -1),
        idx_open=col_idx.get("OPEN_DATE", -1),
        idx_close=col_idx.get("CLOSE_CASE_DATE", -1),
        idx_type=col_idx.get("INSP_TYPE", -1),
        idx_naics=col_idx.get("NAICS_CODE", -1),
    )


def _slice_chunk_boundaries(
    data: bytes,
    index: int,
    total_chunks: int,
) -> tuple[bool, bytes, bytes, bytes]:
    """Split a chunk into (has_newline, prefix, complete_middle, suffix)."""
    if total_chunks <= 1:
        return True, b"", data, b""
    if index == 0:
        last_nl = data.rfind(b"\n")
        if last_nl == -1:
            return False, b"", b"", data
        return True, b"", data[:last_nl], data[last_nl + 1 :]
    if index == total_chunks - 1:
        first_nl = data.find(b"\n")
        if first_nl == -1:
            return False, data, b"", b""
        return True, data[:first_nl], data[first_nl + 1 :], b""
    first_nl = data.find(b"\n")
    if first_nl == -1:
        return False, data, b"", b""
    last_nl = data.rfind(b"\n")
    middle = data[first_nl + 1 : last_nl] if last_nl > first_nl else b""
    return True, data[:first_nl], middle, data[last_nl + 1 :]


def _stitch_boundary_lines(
    boundaries: list[tuple[bool, bytes, bytes]],
) -> list[tuple[int, bytes]]:
    """Reassemble partial lines split across Range boundaries, tagged with insertion slot."""
    if len(boundaries) <= 1:
        return []
    stitched: list[tuple[int, bytes]] = []
    carry = boundaries[0][2]
    carry_slot = 0
    for idx in range(1, len(boundaries)):
        has_nl, prefix, suffix = boundaries[idx]
        if not has_nl:
            carry += prefix
            continue
        line = carry + prefix
        if line:
            stitched.append((carry_slot, line))
        carry = suffix
        carry_slot = idx
    if carry:
        stitched.append((carry_slot, carry))
    return stitched


def _parse_violations_body(
    body_bytes: bytes,
    cols: _ViolationCols,
) -> tuple[dict[str, int], dict[str, float], int]:
    """Parse violation CSV lines in bounded byte slices using an unquoted byte-split fast path."""
    agg_cnt: dict[str, int] = {}
    agg_pen: dict[str, float] = {}
    cnt_get = agg_cnt.get
    pen_get = agg_pen.get
    idx_act = cols.idx_act
    idx_pen = cols.idx_pen
    idx_del = cols.idx_del
    max_split = cols.max_split
    zero_b = _ZERO_PENALTY_BYTES
    zero_s = _ZERO_PENALTY_STRS
    count = 0

    total_len = len(body_bytes)
    pos = 0
    while pos < total_len:
        end = min(total_len, pos + _PARSE_SLICE_BYTES)
        if end < total_len:
            nl = body_bytes.find(b"\n", end)
            end = total_len if nl == -1 else nl
        chunk_slice = body_bytes[pos:end]
        pos = end + 1

        quoted_lines: list[str] = []
        for line in chunk_slice.splitlines():
            if not line:
                continue
            count += 1
            if b'"' not in line:
                parts = line.split(b",", max_split)
                n = len(parts)
                if idx_del != -1 and idx_del < n and parts[idx_del].strip():
                    continue
                if idx_act >= n:
                    continue
                act_b = parts[idx_act].strip()
                if not act_b:
                    continue
                act = (
                    act_b.decode("ascii")
                    if act_b.isascii()
                    else act_b.decode("utf-8", errors="replace")
                )
                pen = 0.0
                if idx_pen < n:
                    pb = parts[idx_pen].strip()
                    if pb not in zero_b:
                        try:
                            pen = float(pb)
                        except ValueError:
                            pen = 0.0
                agg_cnt[act] = cnt_get(act, 0) + 1
                if pen:
                    agg_pen[act] = pen_get(act, 0.0) + pen
                elif act not in agg_pen:
                    agg_pen[act] = 0.0
            else:
                quoted_lines.append(line.decode("utf-8", errors="replace"))

        if quoted_lines:
            for row in csv.reader(quoted_lines):
                n = len(row)
                if idx_del != -1 and idx_del < n and row[idx_del].strip():
                    continue
                if idx_act >= n:
                    continue
                act = row[idx_act].strip()
                if not act:
                    continue
                pen = 0.0
                if idx_pen < n:
                    ps = row[idx_pen].strip()
                    if ps not in zero_s:
                        try:
                            pen = float(ps)
                        except ValueError:
                            pen = 0.0
                agg_cnt[act] = cnt_get(act, 0) + 1
                if pen:
                    agg_pen[act] = pen_get(act, 0.0) + pen
                elif act not in agg_pen:
                    agg_pen[act] = 0.0

        if pos < total_len:
            time.sleep(_GIL_YIELD_SECONDS)

    return agg_cnt, agg_pen, count


def _parse_violations_csv(raw_bytes: bytes) -> tuple[dict[str, tuple[int, float]], int]:
    header_cols, body = _split_csv_header(raw_bytes)
    cols = _parse_violation_cols(header_cols)
    agg_cnt, agg_pen, count = _parse_violations_body(body, cols)
    return {k: (agg_cnt[k], round(agg_pen[k], 2)) for k in agg_cnt}, count


def _parse_inspections_body(body_bytes: bytes, cols: _InspectionCols) -> list[_InspectionRow]:
    """Parse inspection CSV lines in bounded slices via C csv.reader + column index ints."""
    idx_act = cols.idx_act
    idx_name = cols.idx_name
    idx_state = cols.idx_state
    idx_city = cols.idx_city
    idx_open = cols.idx_open
    idx_close = cols.idx_close
    idx_type = cols.idx_type
    idx_naics = cols.idx_naics

    rows: list[_InspectionRow] = []
    append = rows.append
    clean_text = _clean_text
    clean_date_cached = _clean_date_cached
    insp_types_get = _INSPECTION_TYPES.get
    intern = sys.intern
    row_cls = _InspectionRow

    date_cache: dict[str, str | None] = {"": None, "NaT": None, "nan": None}
    city_cache: dict[str, str | None] = {"": None, "nan": None, "NaN": None}
    state_cache: dict[str, str | None] = {"": None, "nan": None, "NaN": None}
    naics_cache: dict[str, str | None] = {"": None, "000000": None, "nan": None, "NaN": None}
    type_cache: dict[str, str | None] = {"": None, "nan": None, "NaN": None}

    total_len = len(body_bytes)
    pos = 0
    while pos < total_len:
        end = min(total_len, pos + _PARSE_SLICE_BYTES)
        if end < total_len:
            nl = body_bytes.find(b"\n", end)
            end = total_len if nl == -1 else nl
        chunk_text = body_bytes[pos:end].decode("utf-8", errors="replace")
        pos = end + 1

        for parts in csv.reader(io.StringIO(chunk_text)):
            n = len(parts)
            if idx_act >= n or idx_name >= n:
                continue
            act = parts[idx_act].strip()
            if not act:
                continue
            name = clean_text(parts[idx_name])
            if not name:
                continue

            if idx_state < n:
                raw_state = parts[idx_state]
                if raw_state in state_cache:
                    state = state_cache[raw_state]
                else:
                    cleaned_state = clean_text(raw_state)
                    state = intern(cleaned_state.upper()[:2]) if cleaned_state else None
                    if len(state_cache) < 2_000:
                        state_cache[raw_state] = state
            else:
                state = None

            if 0 <= idx_city < n:
                raw_city = parts[idx_city]
                if raw_city in city_cache:
                    city = city_cache[raw_city]
                else:
                    cleaned_city = clean_text(raw_city)
                    city = intern(cleaned_city) if cleaned_city else None
                    if len(city_cache) < 50_000:
                        city_cache[raw_city] = city
            else:
                city = None

            if 0 <= idx_open < n:
                raw_open = parts[idx_open]
                open_date = (
                    date_cache[raw_open]
                    if raw_open in date_cache
                    else clean_date_cached(raw_open, date_cache)
                )
            else:
                open_date = None

            if 0 <= idx_close < n:
                raw_close = parts[idx_close]
                close_date = (
                    date_cache[raw_close]
                    if raw_close in date_cache
                    else clean_date_cached(raw_close, date_cache)
                )
                case_status = "closed" if close_date else "open"
            else:
                case_status = "open"

            if 0 <= idx_type < n:
                raw_type = parts[idx_type]
                if raw_type in type_cache:
                    insp_type = type_cache[raw_type]
                else:
                    cleaned_type = clean_text(raw_type)
                    insp_type = (
                        intern(insp_types_get(cleaned_type.upper(), cleaned_type))
                        if cleaned_type
                        else None
                    )
                    if len(type_cache) < 500:
                        type_cache[raw_type] = insp_type
            else:
                insp_type = None

            if 0 <= idx_naics < n:
                raw_naics = parts[idx_naics]
                if raw_naics in naics_cache:
                    naics_code = naics_cache[raw_naics]
                else:
                    cleaned_naics = clean_text(raw_naics)
                    naics_code = (
                        intern(cleaned_naics)
                        if cleaned_naics and cleaned_naics != "000000"
                        else None
                    )
                    if len(naics_cache) < 10_000:
                        naics_cache[raw_naics] = naics_code
            else:
                naics_code = None

            estab_lower = None if (name.isascii() and name == name.upper()) else name.casefold()
            append(
                row_cls(
                    activity_nr=act,
                    establishment_name=name,
                    establishment_lower=estab_lower,
                    city=city,
                    state=state,
                    open_date=open_date,
                    case_status=case_status,
                    inspection_type=insp_type,
                    naics_code=naics_code,
                )
            )

        if pos < total_len:
            time.sleep(_GIL_YIELD_SECONDS)

    return rows


def _parse_inspections_csv(raw_bytes: bytes) -> tuple[_InspectionRow, ...]:
    header_cols, body = _split_csv_header(raw_bytes)
    cols = _parse_inspection_cols(header_cols)
    rows = _parse_inspections_body(body, cols)
    if not rows:
        raise UpstreamError("DOL OSHA inspection CSV contained no readable inspection rows.")
    return tuple(rows)


def _merge_violation_parts(
    parts: list[tuple[dict[str, int], dict[str, float], int]],
) -> tuple[dict[str, tuple[int, float]], int]:
    total_cnt: dict[str, int] = {}
    total_pen: dict[str, float] = {}
    total_rows = 0
    for part_cnt, part_pen, count in parts:
        total_rows += count
        for act, cnt in part_cnt.items():
            total_cnt[act] = total_cnt.get(act, 0) + cnt
            total_pen[act] = total_pen.get(act, 0.0) + part_pen[act]
    return {k: (total_cnt[k], round(total_pen[k], 2)) for k in total_cnt}, total_rows


def _unwrap_exception_group(exc: ExceptionGroup[Exception]) -> Exception:
    for err in exc.exceptions:
        if isinstance(err, PergamonError):
            return err
    return exc.exceptions[0]


class OshaViolationsAdapter(SourceAdapter):
    """Search U.S. DOL OSHA workplace inspections, citations, and penalties."""

    provider_id = "osha-violations"
    discovery_hosts = _ALLOWED_HOSTS

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self.settings = settings
        self.http = http
        self._memory = Memory(ttl_seconds=_CACHE_TTL_SECONDS)
        self._inflight: asyncio.Task[_OshaCatalog] | None = None
        super().__init__()

    def _clear_inflight(self, task: asyncio.Task[_OshaCatalog]) -> None:
        if self._inflight is task:
            self._inflight = None
        if not task.cancelled():
            task.exception()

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

    async def _locate_latest_zip_entry(self, url: str) -> _ZipEntryLocation:
        """Locate the newest CSV entry in a remote ZIP using bounded HTTP Range requests."""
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
            if cd_offset >= tail_start and cd_offset + cd_size <= total_size:
                cd_slice_start = cd_offset - tail_start
                cd_bytes = tail_res.content[cd_slice_start : cd_slice_start + cd_size]
            else:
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
                cd_bytes = cd_res.content
            entries = _parse_central_directory(cd_bytes)
            csv_entries = [e for e in entries if e.name.lower().endswith(".csv")]
            if not csv_entries:
                raise UpstreamError("DOL OSHA ZIP archive contained no CSV chunks.")
            entry = csv_entries[-1]
            if entry.compressed_size <= 0:
                raise UpstreamError(f"DOL OSHA chunk {entry.name} is empty.")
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
            return _ZipEntryLocation(entry=entry, data_start=data_start, inline_bytes=None)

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
        return _ZipEntryLocation(entry=entry, data_start=None, inline_bytes=raw)

    async def _fetch_range(self, url: str, start: int, end: int) -> bytes:
        part = await self.http.get(
            url,
            allowed_hosts=_ALLOWED_HOSTS,
            headers={
                "Range": f"bytes={start}-{end}",
                "Accept-Encoding": "identity",
            },
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(part, provider=self.provider_id)
        return part.content

    def _chunk_ranges(self, entry: _ZipEntry, data_start: int) -> list[tuple[int, int]]:
        step = min(_RANGE_CHUNK_BYTES, self.settings.max_response_bytes)
        ranges: list[tuple[int, int]] = []
        pos = 0
        while pos < entry.compressed_size:
            end = min(entry.compressed_size, pos + step) - 1
            ranges.append((data_start + pos, data_start + end))
            pos += step
        return ranges

    async def _download_whole_entry(self, url: str, loc: _ZipEntryLocation) -> bytes:
        if loc.inline_bytes is not None:
            return await asyncio.to_thread(_decode_entry_bytes, loc.inline_bytes, loc.entry.method)
        if loc.data_start is None:
            raise UpstreamError("DOL OSHA ZIP entry data offset is unavailable.")
        ranges = self._chunk_ranges(loc.entry, loc.data_start)
        chunks = await asyncio.gather(*(self._fetch_range(url, s, e) for s, e in ranges))
        return await asyncio.to_thread(_decode_entry_bytes, b"".join(chunks), loc.entry.method)

    async def _stream_parse_violations(
        self,
        url: str,
        loc: _ZipEntryLocation,
        parse_sem: asyncio.Semaphore,
    ) -> tuple[dict[str, tuple[int, float]], int]:
        if loc.inline_bytes is not None or loc.entry.method != 0:
            raw = await self._download_whole_entry(url, loc)
            async with parse_sem:
                return await asyncio.to_thread(_parse_violations_csv, raw)

        if loc.data_start is None:
            raise UpstreamError("DOL OSHA ZIP entry data offset is unavailable.")
        ranges = self._chunk_ranges(loc.entry, loc.data_start)
        total_chunks = len(ranges)
        if total_chunks == 1:
            raw = await self._fetch_range(url, ranges[0][0], ranges[0][1])
            async with parse_sem:
                return await asyncio.to_thread(_parse_violations_csv, raw)

        header_ready = asyncio.Event()
        cols_box: list[_ViolationCols] = []
        boundaries: list[tuple[bool, bytes, bytes]] = [(False, b"", b"")] * total_chunks
        parsed_parts: list[tuple[dict[str, int], dict[str, float], int]] = []

        async def _worker(idx: int, start: int, end: int) -> None:
            raw = await self._fetch_range(url, start, end)
            if idx == 0:
                header_cols, body = _split_csv_header(raw)
                cols_box.append(_parse_violation_cols(header_cols))
                header_ready.set()
                data = body
            else:
                await header_ready.wait()
                data = raw
            has_nl, prefix, middle, suffix = _slice_chunk_boundaries(data, idx, total_chunks)
            boundaries[idx] = (has_nl, prefix, suffix)
            del raw, data
            if middle:
                async with parse_sem:
                    part = await asyncio.to_thread(_parse_violations_body, middle, cols_box[0])
                parsed_parts.append(part)

        try:
            async with asyncio.TaskGroup() as tg:
                for idx, (start, end) in enumerate(ranges):
                    tg.create_task(_worker(idx, start, end))
        except* Exception as eg:
            raise _unwrap_exception_group(eg) from None

        stitched = _stitch_boundary_lines(boundaries)
        if stitched:
            boundary_blob = b"\n".join(line for _, line in stitched)
            async with parse_sem:
                parsed_parts.append(
                    await asyncio.to_thread(_parse_violations_body, boundary_blob, cols_box[0])
                )
        async with parse_sem:
            return await asyncio.to_thread(_merge_violation_parts, parsed_parts)

    async def _stream_parse_inspections(
        self,
        url: str,
        loc: _ZipEntryLocation,
        parse_sem: asyncio.Semaphore,
    ) -> tuple[_InspectionRow, ...]:
        if loc.inline_bytes is not None or loc.entry.method != 0:
            raw = await self._download_whole_entry(url, loc)
            async with parse_sem:
                return await asyncio.to_thread(_parse_inspections_csv, raw)

        if loc.data_start is None:
            raise UpstreamError("DOL OSHA ZIP entry data offset is unavailable.")
        ranges = self._chunk_ranges(loc.entry, loc.data_start)
        total_chunks = len(ranges)
        if total_chunks == 1:
            raw = await self._fetch_range(url, ranges[0][0], ranges[0][1])
            async with parse_sem:
                return await asyncio.to_thread(_parse_inspections_csv, raw)

        header_ready = asyncio.Event()
        cols_box: list[_InspectionCols] = []
        boundaries: list[tuple[bool, bytes, bytes]] = [(False, b"", b"")] * total_chunks
        chunk_rows: list[list[_InspectionRow]] = [[] for _ in range(total_chunks)]

        async def _worker(idx: int, start: int, end: int) -> None:
            raw = await self._fetch_range(url, start, end)
            if idx == 0:
                header_cols, body = _split_csv_header(raw)
                cols_box.append(_parse_inspection_cols(header_cols))
                header_ready.set()
                data = body
            else:
                await header_ready.wait()
                data = raw
            has_nl, prefix, middle, suffix = _slice_chunk_boundaries(data, idx, total_chunks)
            boundaries[idx] = (has_nl, prefix, suffix)
            del raw, data
            if middle:
                async with parse_sem:
                    chunk_rows[idx] = await asyncio.to_thread(
                        _parse_inspections_body, middle, cols_box[0]
                    )

        try:
            async with asyncio.TaskGroup() as tg:
                for idx, (start, end) in enumerate(ranges):
                    tg.create_task(_worker(idx, start, end))
        except* Exception as eg:
            raise _unwrap_exception_group(eg) from None

        stitched = _stitch_boundary_lines(boundaries)
        boundary_by_slot: dict[int, list[_InspectionRow]] = {}
        for slot, line in stitched:
            parsed_boundary = _parse_inspections_body(line, cols_box[0])
            if parsed_boundary:
                boundary_by_slot.setdefault(slot, []).extend(parsed_boundary)

        def _assemble() -> tuple[_InspectionRow, ...]:
            ordered: list[_InspectionRow] = []
            for idx, part_rows in enumerate(chunk_rows):
                ordered.extend(part_rows)
                part_rows.clear()
                extra = boundary_by_slot.get(idx)
                if extra:
                    ordered.extend(extra)
            if not ordered:
                raise UpstreamError(
                    "DOL OSHA inspection CSV contained no readable inspection rows."
                )
            return tuple(ordered)

        async with parse_sem:
            return await asyncio.to_thread(_assemble)

    async def _build_catalog(self) -> _OshaCatalog:
        insp_loc, viol_loc = await asyncio.gather(
            self._locate_latest_zip_entry(INSPECTION_ZIP_URL),
            self._locate_latest_zip_entry(VIOLATION_ZIP_URL),
        )
        # Serialize CPU-bound CSV parsing across one worker thread while network downloads stay
        # 4-way concurrent; prevents GIL convoying and keeps event-loop stalls minimal.
        parse_sem = asyncio.Semaphore(1)
        inspections, (violations, viol_count) = await asyncio.gather(
            self._stream_parse_inspections(INSPECTION_ZIP_URL, insp_loc, parse_sem),
            self._stream_parse_violations(VIOLATION_ZIP_URL, viol_loc, parse_sem),
        )

        def _finalize() -> _OshaCatalog:
            insp_acts = {row.activity_nr for row in inspections}
            pruned_violations = {act: val for act, val in violations.items() if act in insp_acts}
            del insp_acts
            free_memory()
            return _OshaCatalog(
                inspections=inspections,
                violations=pruned_violations,
                inspection_chunk=insp_loc.entry.name,
                violation_chunk=viol_loc.entry.name,
                total_inspections_indexed=len(inspections),
                total_violations_indexed=viol_count,
            )

        return await asyncio.to_thread(_finalize)

    async def _load_catalog(self) -> _OshaCatalog:
        task = self._inflight
        if task is None or task.done():
            task = asyncio.create_task(
                self._memory.remember("osha-catalog", self._build_catalog)
            )
            self._inflight = task
            task.add_done_callback(self._clear_inflight)
        return await asyncio.shield(task)

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "inspections.search" or not isinstance(
            options, OshaViolationsSearchInput
        ):
            raise UpstreamError("Expected inspections.search with OshaViolationsSearchInput.")

        catalog = await self._load_catalog()
        needle_cf = options.company_name.casefold() if options.company_name else None
        needle_upper = needle_cf.upper() if (needle_cf and needle_cf.isascii()) else None
        violations = catalog.violations
        zero_viol = (0, 0.0)

        matched: list[tuple[_InspectionRow, int, float]] = []
        for row in catalog.inspections:
            if options.state and row.state != options.state:
                continue
            if needle_cf is not None:
                if row.establishment_lower is None:
                    if needle_upper is None or needle_upper not in row.establishment_name:
                        continue
                elif needle_cf not in row.establishment_lower:
                    continue
            viol_count, total_pen = violations.get(row.activity_nr, zero_viol)
            if options.violations_only and viol_count == 0:
                continue
            if options.min_penalty is not None and total_pen < options.min_penalty:
                continue
            matched.append((row, viol_count, total_pen))

        matched.sort(
            key=lambda entry: (entry[2], entry[1], entry[0].open_date or ""),
            reverse=True,
        )
        total_matches = len(matched)
        selected = matched[: options.limit]

        primitives: list[Primitive] = []
        records: list[dict[str, JsonValue]] = []
        for item, viol_count, total_pen in selected:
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
                    "total_current_penalty": total_pen,
                    "violation_count": viol_count,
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
                        f"({viol_count} violations, ${total_pen:,.2f})"
                    ),
                    metric="osha_current_penalty_usd",
                    value=total_pen,
                    unit="USD",
                    observed_at=observed_at,
                    url=detail_url,
                    identifiers={"osha_activity_nr": item.activity_nr},
                    labels=[
                        "statutory",
                        "osha_inspection",
                        item.case_status,
                        *(["has_violations"] if viol_count else []),
                    ],
                    dimensions={
                        "establishment_name": item.establishment_name,
                        "city": item.city,
                        "state": item.state,
                        "open_date": item.open_date,
                        "case_status": item.case_status,
                        "inspection_type": item.inspection_type,
                        "violation_count": viol_count,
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
