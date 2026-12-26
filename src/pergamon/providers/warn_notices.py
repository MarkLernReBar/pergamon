"""State WARN Act layoff and plant closure notices across seven US states.

Queries official zero-key public WARN Act feeds published by state labor agencies:
- TX: Texas Workforce Commission Socrata API (``data.texas.gov``, dataset ``8w53-c4f6``)
- CA: California EDD Detailed WARN Report workbook (``edd.ca.gov``)
- IN: Indiana Department of Workforce Development WARN table (``www.in.gov``)
- MD: Maryland Department of Labor WARN table (``labor.maryland.gov``)
- VA: Virginia Works WARN table (``www.virginiaworks.gov``)
- WI: Wisconsin Department of Workforce Development layoff table (``dwd.wisconsin.gov``)
- IA: Iowa Workforce Development multi-year WARN workbook (``workforce.iowa.gov``)

Personal contact names and email addresses are intentionally excluded from all outputs.
"""

from __future__ import annotations

import asyncio
import html
import io
import re
import warnings
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Literal, cast
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag
from openpyxl import load_workbook  # type: ignore[import-untyped]
from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Event, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.utils import as_object

WarnState = Literal["TX", "CA", "IN", "MD", "VA", "WI", "IA"]
COVERED_STATES: tuple[WarnState, ...] = ("TX", "CA", "IN", "MD", "VA", "WI", "IA")
_STATE_NAMES: dict[str, WarnState] = {
    "tx": "TX",
    "texas": "TX",
    "ca": "CA",
    "california": "CA",
    "in": "IN",
    "indiana": "IN",
    "md": "MD",
    "maryland": "MD",
    "va": "VA",
    "virginia": "VA",
    "wi": "WI",
    "wisconsin": "WI",
    "ia": "IA",
    "iowa": "IA",
}

TX_WARN_URL = "https://data.texas.gov/resource/8w53-c4f6.json"
CA_WARN_URL = "https://edd.ca.gov/siteassets/files/jobs_and_training/warn/warn_report1.xlsx"
IN_WARN_URL = "https://www.in.gov/dwd/warn-notices/current-warn-notices/"
MD_WARN_URL = "https://labor.maryland.gov/employment/warn.shtml"
VA_WARN_URL = "https://virginiaworks.gov/warn-notices"
WI_WARN_URL = "https://dwd.wisconsin.gov/dislocatedworker/layoff-notices"
IA_WARN_URL = "https://workforce.iowa.gov/media/1190/download?inline"

_ALLOWED_HOSTS = (
    "data.texas.gov",
    "edd.ca.gov",
    "www.in.gov",
    "labor.maryland.gov",
    "virginiaworks.gov",
    "www.virginiaworks.gov",
    "dwd.wisconsin.gov",
    "workforce.iowa.gov",
)

_CACHE_TTL_SECONDS = 21_600.0
_TIMEOUT_SECONDS = 30.0

_SHORT_TYPES = {
    "CL": "Closure",
    "LO": "Layoff",
    "WR": "WARN Layoff/Closure",
}


def _clean(value: object) -> str | None:
    if value is None:
        return None
    text = html.unescape(" ".join(str(value).split()))
    return text or None


def _parse_date(value: object) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = _clean(value)
    if not text:
        return None
    iso = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    if iso:
        return iso.group(1)
    mdy = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if mdy:
        return f"{mdy.group(3)}-{int(mdy.group(1)):02d}-{int(mdy.group(2)):02d}"
    mdy2 = re.search(r"(\d{1,2})/(\d{1,2})/(\d{2})\b", text)
    if mdy2:
        year = 2000 + int(mdy2.group(3))
        return f"{year:04d}-{int(mdy2.group(1)):02d}-{int(mdy2.group(2)):02d}"
    return None


def _parse_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value >= 0 else None
    text = _clean(value)
    if not text:
        return None
    match = re.search(r"\b(\d[\d,]*)\b", text)
    if not match:
        return None
    try:
        return int(match.group(1).replace(",", ""))
    except ValueError:
        return None


def _extract_ca_city(address: str | None) -> str | None:
    if not address:
        return None
    # EDD addresses typically separate street and city with two spaces before "CA <zip>".
    raw = str(address)
    match = re.search(r"\s{2,}([A-Za-z][A-Za-z .'-]+?)\s+CA\s+\d{5}", raw)
    if match:
        return _clean(match.group(1))
    match2 = re.search(r",\s*([A-Za-z][A-Za-z .'-]+?),?\s+CA\b", raw)
    if match2:
        return _clean(match2.group(1))
    return None


def _extract_md_city(location: str | None, local_area: str | None) -> str | None:
    if location:
        match = re.search(
            r"(?:Road|Rd\.?|Street|St\.?|Avenue|Ave\.?|Drive|Dr\.?|Boulevard|Blvd\.?|"
            r"Lane|Ln\.?|Way|Parkway|Pkwy\.?|Court|Ct\.?|Circle|Place|Plaza|Pike|Suite\s+\S+)\s+"
            r"([A-Za-z][A-Za-z .'-]+?),\s*[A-Z]{2}\b",
            location,
            re.IGNORECASE,
        )
        if match:
            return _clean(match.group(1))
        before_state = re.search(r"([A-Za-z][A-Za-z .'-]{1,35}),\s*MD\b", location)
        if before_state:
            tail = before_state.group(1).strip()
            parts = tail.split()
            return " ".join(parts[-2:]) if len(parts) > 2 else tail
    return _clean(local_area)


def _extract_va_company(cell: Tag) -> tuple[str | None, str | None]:
    link = cell.find("a", href=True)
    pdf_url: str | None = None
    if link is not None:
        href = str(link.get("href") or "").strip()
        if href:
            pdf_url = urljoin(VA_WARN_URL, href)
        name = _clean(link.get_text(" ", strip=True))
        if name:
            return name, pdf_url
    # When no link exists, the first line before <br> is the employer name.
    first_chunk = cell.get_text("\n", strip=True).splitlines()
    return (_clean(first_chunk[0]) if first_chunk else None), pdf_url


@dataclass(frozen=True, slots=True)
class _WarnNotice:
    company: str
    company_lower: str
    city: str | None
    state: WarnState
    notice_date: str | None
    effective_date: str | None
    employees_affected: int | None
    layoff_type: str | None
    source_url: str


class WarnNoticesSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    company_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Employer or job-site name substring (for example, 'Genentech' or 'Wells Fargo')."
        ),
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=30,
        description=(
            "Optional covered US state (code or name): TX, CA, IN, MD, VA, WI, or IA. "
            "Omit to search across all seven covered states."
        ),
    )
    min_employees: int | None = Field(
        default=None,
        ge=1,
        le=1_000_000,
        description="Optional minimum number of affected employees.",
    )
    limit: int = Field(
        default=20,
        ge=1,
        le=50,
        description="Maximum matching WARN notices to return (1 to 50).",
    )

    @field_validator("state")
    @classmethod
    def _validate_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        key = " ".join(re.findall(r"[a-z]+", value.casefold()))
        code = _STATE_NAMES.get(key)
        if not code:
            supported = ", ".join(COVERED_STATES)
            raise ValueError(
                f"State {value!r} is not covered yet. Covered WARN states: {supported}."
            )
        return code

    @model_validator(mode="after")
    def _require_filter(self) -> WarnNoticesSearchInput:
        if not self.company_name and not self.state:
            raise ValueError("Provide at least one of company_name or state.")
        return self


def _parse_tx_json(payload: JsonValue, source_url: str) -> tuple[_WarnNotice, ...]:
    if not isinstance(payload, list):
        raise UpstreamError("Texas WARN Socrata API did not return a JSON row list.")
    notices: list[_WarnNotice] = []
    for raw in payload:
        row = as_object(raw)
        company = _clean(row.get("job_site_name"))
        if not company:
            continue
        notices.append(
            _WarnNotice(
                company=company,
                company_lower=company.casefold(),
                city=_clean(row.get("city_name")),
                state="TX",
                notice_date=_parse_date(row.get("notice_date")),
                effective_date=_parse_date(row.get("layoff_date")),
                employees_affected=_parse_int(row.get("total_layoff_number")),
                layoff_type=None,
                source_url=source_url,
            )
        )
    return tuple(notices)


def _find_cell(
    header_idx: dict[str, int], row: tuple[object, ...], key_part: str
) -> object:
    for key, idx in header_idx.items():
        if key_part in key and idx < len(row):
            return row[idx]
    return None


def _parse_ca_xlsx(content: bytes) -> tuple[_WarnNotice, ...]:
    if content[:2] != b"PK":
        raise UpstreamError("California EDD WARN report did not return a valid Excel workbook.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise UpstreamError("California EDD WARN Excel workbook could not be read.") from exc
    try:
        sheet_name = next((s for s in wb.sheetnames if "detailed warn" in s.casefold()), None)
        if sheet_name is None:
            raise UpstreamError("California EDD WARN workbook is missing the Detailed WARN sheet.")
        ws = wb[sheet_name]
        header_idx: dict[str, int] | None = None
        notices: list[_WarnNotice] = []
        for raw_row in ws.iter_rows(values_only=True):
            if header_idx is None:
                norm = [re.sub(r"\s+", " ", str(cell or "")).strip().casefold() for cell in raw_row]
                if "company" in norm and any("notice" in h for h in norm):
                    header_idx = {h: i for i, h in enumerate(norm) if h}
                continue
            comp_i = header_idx.get("company")
            if comp_i is None or comp_i >= len(raw_row):
                continue
            company = _clean(raw_row[comp_i])
            if not company or company.casefold().startswith("total"):
                continue

            addr = _clean(_find_cell(header_idx, raw_row, "address"))
            county = _clean(_find_cell(header_idx, raw_row, "county"))
            city = _extract_ca_city(str(_find_cell(header_idx, raw_row, "address") or "")) or county
            notices.append(
                _WarnNotice(
                    company=company,
                    company_lower=company.casefold(),
                    city=city if city else addr,
                    state="CA",
                    notice_date=_parse_date(_find_cell(header_idx, raw_row, "notice")),
                    effective_date=_parse_date(_find_cell(header_idx, raw_row, "effective")),
                    employees_affected=_parse_int(_find_cell(header_idx, raw_row, "employee")),
                    layoff_type=_clean(_find_cell(header_idx, raw_row, "layoff")),
                    source_url=CA_WARN_URL,
                )
            )
        if header_idx is None:
            raise UpstreamError("California EDD WARN sheet had no readable header row.")
        return tuple(notices)
    finally:
        wb.close()


def _parse_in_html(html_text: str) -> tuple[_WarnNotice, ...]:
    soup = BeautifulSoup(html_text, "html.parser")
    table = soup.find("table")
    if table is None:
        raise UpstreamError("Indiana WARN page contained no data table.")
    rows = table.find_all("tr")
    if not rows:
        raise UpstreamError("Indiana WARN table was empty.")
    headers = [th.get_text(" ", strip=True).casefold() for th in rows[0].find_all(["th", "td"])]
    if "company" not in headers or not any("notice" in h for h in headers):
        raise UpstreamError("Indiana WARN table headers did not match expected schema.")
    notices: list[_WarnNotice] = []
    for tr in rows[1:]:
        cols = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(cols) < 5:
            continue
        company = _clean(cols[0])
        if not company:
            continue
        raw_type = _clean(cols[7]) if len(cols) > 7 else None
        layoff_type = _SHORT_TYPES.get((raw_type or "").upper(), raw_type)
        notices.append(
            _WarnNotice(
                company=company,
                company_lower=company.casefold(),
                city=_clean(cols[1]),
                state="IN",
                notice_date=_parse_date(cols[3]),
                effective_date=_parse_date(cols[4]),
                employees_affected=_parse_int(cols[2]),
                layoff_type=layoff_type,
                source_url=IN_WARN_URL,
            )
        )
    if not notices:
        raise UpstreamError("Indiana WARN table yielded zero readable notices.")
    return tuple(notices)


def _parse_md_html(html_text: str) -> tuple[_WarnNotice, ...]:
    soup = BeautifulSoup(html_text, "html.parser")
    table = soup.find("table")
    if table is None:
        raise UpstreamError("Maryland WARN page contained no data table.")
    rows = table.find_all("tr")
    if not rows:
        raise UpstreamError("Maryland WARN table was empty.")
    headers = [th.get_text(" ", strip=True).casefold() for th in rows[0].find_all(["th", "td"])]
    if "company" not in headers or not any("notice" in h for h in headers):
        raise UpstreamError("Maryland WARN table headers did not match expected schema.")
    notices: list[_WarnNotice] = []
    for tr in rows[1:]:
        cols = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(cols) < 7:
            continue
        company = _clean(cols[2])
        if not company:
            continue
        notices.append(
            _WarnNotice(
                company=company,
                company_lower=company.casefold(),
                city=_extract_md_city(_clean(cols[3]), _clean(cols[4])),
                state="MD",
                notice_date=_parse_date(cols[0]),
                effective_date=_parse_date(cols[6]),
                employees_affected=_parse_int(cols[5]),
                layoff_type=_clean(cols[7]) if len(cols) > 7 else None,
                source_url=MD_WARN_URL,
            )
        )
    if not notices:
        raise UpstreamError("Maryland WARN table yielded zero readable notices.")
    return tuple(notices)


def _parse_va_html(html_text: str) -> tuple[_WarnNotice, ...]:
    soup = BeautifulSoup(html_text, "html.parser")
    table = soup.find("table")
    if table is None:
        raise UpstreamError("Virginia WARN page contained no data table.")
    rows = table.find_all("tr")
    if not rows:
        raise UpstreamError("Virginia WARN table was empty.")
    headers = [th.get_text(" ", strip=True).casefold() for th in rows[0].find_all(["th", "td"])]
    if "company" not in headers or not any("impact" in h or "notice" in h for h in headers):
        raise UpstreamError("Virginia WARN table headers did not match expected schema.")
    notices: list[_WarnNotice] = []
    for tr in rows[1:]:
        tds = tr.find_all("td")
        if len(tds) < 5:
            continue
        company, pdf_url = _extract_va_company(tds[0])
        if not company:
            continue
        loc = _clean(tds[4].get_text(" ", strip=True))
        city = re.sub(r",\s*VA\b$", "", loc or "", flags=re.IGNORECASE).strip() or None
        layoff_type = _clean(tds[6].get_text(" ", strip=True)) if len(tds) > 6 else None
        notices.append(
            _WarnNotice(
                company=company,
                company_lower=company.casefold(),
                city=city,
                state="VA",
                notice_date=_parse_date(tds[1].get_text(" ", strip=True)),
                effective_date=_parse_date(tds[2].get_text(" ", strip=True)),
                employees_affected=_parse_int(tds[3].get_text(" ", strip=True)),
                layoff_type=layoff_type,
                source_url=pdf_url or VA_WARN_URL,
            )
        )
    if not notices:
        raise UpstreamError("Virginia WARN table yielded zero readable notices.")
    return tuple(notices)


def _parse_wi_html(html_text: str) -> tuple[_WarnNotice, ...]:
    soup = BeautifulSoup(html_text, "html.parser")
    tables = soup.find_all("table")
    if not tables:
        raise UpstreamError("Wisconsin WARN page contained no data tables.")
    notices: list[_WarnNotice] = []
    matched_schema = False
    for table in tables:
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue
        headers = [th.get_text(" ", strip=True).casefold() for th in rows[0].find_all(["th", "td"])]
        if "company" not in headers or not any("affected" in h or "notice" in h for h in headers):
            continue
        matched_schema = True
        for tr in rows[1:]:
            cols = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if len(cols) < 6:
                continue
            company = _clean(cols[0])
            if not company:
                continue
            raw_type = _clean(cols[4])
            layoff_type = _SHORT_TYPES.get((raw_type or "").upper(), raw_type)
            notices.append(
                _WarnNotice(
                    company=company,
                    company_lower=company.casefold(),
                    city=_clean(cols[1]),
                    state="WI",
                    notice_date=_parse_date(cols[3]),
                    effective_date=_parse_date(cols[5]),
                    employees_affected=_parse_int(cols[2]),
                    layoff_type=layoff_type,
                    source_url=WI_WARN_URL,
                )
            )
    if not matched_schema or not notices:
        raise UpstreamError("Wisconsin WARN page contained no readable layoff tables.")
    return tuple(notices)


def _parse_ia_xlsx(content: bytes) -> tuple[_WarnNotice, ...]:
    if content[:2] != b"PK":
        raise UpstreamError("Iowa WARN log did not return a valid Excel workbook.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise UpstreamError("Iowa WARN Excel workbook could not be read.") from exc
    try:
        notices: list[_WarnNotice] = []
        matched_schema = False
        for sheet_name in wb.sheetnames:
            if not re.fullmatch(r"20\d{2}", sheet_name.strip()):
                continue
            ws = wb[sheet_name]
            header_idx: dict[str, int] | None = None
            for raw_row in ws.iter_rows(values_only=True):
                if header_idx is None:
                    norm = [str(c or "").strip().casefold() for c in raw_row]
                    if "company" in norm and any("notice" in h for h in norm):
                        header_idx = {h: i for i, h in enumerate(norm) if h}
                        matched_schema = True
                    continue
                comp_i = header_idx.get("company")
                if comp_i is None or comp_i >= len(raw_row):
                    continue
                company = _clean(raw_row[comp_i])
                if not company:
                    continue

                notices.append(
                    _WarnNotice(
                        company=company,
                        company_lower=company.casefold(),
                        city=_clean(_find_cell(header_idx, raw_row, "city")),
                        state="IA",
                        notice_date=_parse_date(_find_cell(header_idx, raw_row, "notice date")),
                        effective_date=_parse_date(_find_cell(header_idx, raw_row, "layoff date")),
                        employees_affected=_parse_int(_find_cell(header_idx, raw_row, "emp")),
                        layoff_type=_clean(_find_cell(header_idx, raw_row, "notice type")),
                        source_url=IA_WARN_URL,
                    )
                )
        if not matched_schema or not notices:
            raise UpstreamError("Iowa WARN workbook contained no readable yearly sheets.")
        return tuple(notices)
    finally:
        wb.close()


class WarnNoticesAdapter(SourceAdapter):
    """Search state WARN Act layoff and plant closure notices across seven US states."""

    provider_id = "warn-notices"
    discovery_hosts = _ALLOWED_HOSTS

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self.settings = settings
        self.http = http
        self._memory = Memory(ttl_seconds=_CACHE_TTL_SECONDS)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="State WARN Act Layoff Notices",
            description=(
                "Search public Worker Adjustment and Retraining Notification (WARN) Act "
                "layoff and plant closure filings across Texas, California, Indiana, Maryland, "
                "Virginia, Wisconsin, and Iowa."
            ),
            homepage="https://data.texas.gov/dataset/Worker-Adjustment-and-Retraining-Notification-WARN/8w53-c4f6",
            license="U.S. State Government public-domain open data (state labor agencies).",
            attribution="State Workforce & Labor Agencies (TX, CA, IN, MD, VA, WI, IA)",
            capabilities=(
                CapabilityDescriptor(
                    id="layoffs.search",
                    input_model=WarnNoticesSearchInput,
                    summary=(
                        "Search state WARN Act layoff and plant closure notices by employer name "
                        "and state across TX, CA, IN, MD, VA, WI, and IA."
                    ),
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"layoffs.search"}

    async def _fetch_tx(self, company_name: str | None) -> tuple[tuple[_WarnNotice, ...], str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if self.settings.socrata_app_token:
            headers["X-App-Token"] = self.settings.socrata_app_token
        params: dict[str, str | int] = {
            "$order": "notice_date DESC",
            "$limit": 200,
        }
        if company_name:
            escaped = company_name.upper().replace("'", "''")
            params["$where"] = f"upper(job_site_name) like '%{escaped}%'"
        result = await self.http.get(
            TX_WARN_URL,
            params=params,
            headers=headers,
            allowed_hosts=_ALLOWED_HOSTS,
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(result, provider=self.provider_id)
        return _parse_tx_json(result.json(), result.url), result.url

    async def _fetch_cached_state(self, state: WarnState) -> tuple[tuple[_WarnNotice, ...], str]:
        async def _build() -> tuple[tuple[_WarnNotice, ...], str]:
            if state == "CA":
                res = await self.http.get(
                    CA_WARN_URL, allowed_hosts=_ALLOWED_HOSTS, timeout_seconds=_TIMEOUT_SECONDS
                )
                ensure_success(res, provider=self.provider_id)
                rows = await asyncio.to_thread(_parse_ca_xlsx, res.content)
                return rows, res.url
            if state == "IN":
                res = await self.http.get(
                    IN_WARN_URL, allowed_hosts=_ALLOWED_HOSTS, timeout_seconds=_TIMEOUT_SECONDS
                )
                ensure_success(res, provider=self.provider_id)
                rows = await asyncio.to_thread(_parse_in_html, res.text)
                return rows, res.url
            if state == "MD":
                res = await self.http.get(
                    MD_WARN_URL, allowed_hosts=_ALLOWED_HOSTS, timeout_seconds=_TIMEOUT_SECONDS
                )
                ensure_success(res, provider=self.provider_id)
                rows = await asyncio.to_thread(_parse_md_html, res.text)
                return rows, res.url
            if state == "VA":
                res = await self.http.get(
                    VA_WARN_URL, allowed_hosts=_ALLOWED_HOSTS, timeout_seconds=_TIMEOUT_SECONDS
                )
                ensure_success(res, provider=self.provider_id)
                rows = await asyncio.to_thread(_parse_va_html, res.text)
                return rows, res.url
            if state == "WI":
                res = await self.http.get(
                    WI_WARN_URL, allowed_hosts=_ALLOWED_HOSTS, timeout_seconds=_TIMEOUT_SECONDS
                )
                ensure_success(res, provider=self.provider_id)
                rows = await asyncio.to_thread(_parse_wi_html, res.text)
                return rows, res.url
            res = await self.http.get(
                IA_WARN_URL, allowed_hosts=_ALLOWED_HOSTS, timeout_seconds=_TIMEOUT_SECONDS
            )
            ensure_success(res, provider=self.provider_id)
            rows = await asyncio.to_thread(_parse_ia_xlsx, res.content)
            return rows, res.url

        return await self._memory.remember(f"warn:{state}", _build)

    async def _query_state(
        self, state: WarnState, company_name: str | None
    ) -> tuple[WarnState, tuple[_WarnNotice, ...], str]:
        if state == "TX":
            rows, url = await self._fetch_tx(company_name)
            return state, rows, url
        rows, url = await self._fetch_cached_state(state)
        return state, rows, url

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "layoffs.search" or not isinstance(options, WarnNoticesSearchInput):
            raise UpstreamError("Expected layoffs.search with WarnNoticesSearchInput.")

        target_states: tuple[WarnState, ...] = (
            (cast(WarnState, options.state),) if options.state else COVERED_STATES
        )
        results = await asyncio.gather(
            *(self._query_state(st, options.company_name) for st in target_states),
            return_exceptions=True,
        )

        all_notices: list[_WarnNotice] = []
        source_urls: list[str] = []
        unavailable: dict[str, str] = {}
        first_error: Exception | None = None

        for st, item in zip(target_states, results, strict=True):
            if isinstance(item, BaseException):
                if isinstance(item, Exception):
                    unavailable[st] = str(item)
                    if first_error is None:
                        first_error = item
                    continue
                raise item
            _, rows, url = item
            all_notices.extend(rows)
            source_urls.append(url)

        if len(unavailable) == len(target_states):
            if isinstance(first_error, UpstreamError):
                raise first_error
            raise UpstreamError(
                f"All queried WARN state feeds failed: {', '.join(sorted(unavailable))}"
            ) from first_error

        needle = options.company_name.casefold() if options.company_name else None
        matched: list[_WarnNotice] = []
        for row in all_notices:
            if needle and needle not in row.company_lower:
                continue
            if options.min_employees is not None and (
                row.employees_affected is None or row.employees_affected < options.min_employees
            ):
                continue
            matched.append(row)

        matched.sort(
            key=lambda r: (r.notice_date or "", r.effective_date or "", r.employees_affected or 0),
            reverse=True,
        )
        total_matches = len(matched)
        selected = matched[: options.limit]

        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for idx, notice in enumerate(selected):
            loc = ", ".join(part for part in (notice.city, notice.state) if part)
            start_at: datetime | None = None
            raw_dt = notice.effective_date or notice.notice_date
            if raw_dt:
                try:
                    start_at = datetime.strptime(raw_dt, "%Y-%m-%d").replace(tzinfo=UTC)
                except ValueError:
                    start_at = None
            slug = re.sub(r"[^a-z0-9]+", "-", notice.company_lower).strip("-")[:32]
            date_tag = notice.notice_date or "undated"
            rec_id = f"{self.provider_id}:{notice.state.lower()}:{date_tag}:{slug}:{idx}"

            records.append(
                {
                    "company": notice.company,
                    "city": notice.city,
                    "state": notice.state,
                    "notice_date": notice.notice_date,
                    "effective_date": notice.effective_date,
                    "employees_affected": notice.employees_affected,
                    "layoff_type": notice.layoff_type,
                    "source_url": notice.source_url,
                }
            )
            primitives.append(
                Event(
                    provider=self.provider_id,
                    id=rec_id,
                    title=(
                        f"{notice.company} — WARN notice ({notice.state}"
                        + (
                            f", {notice.employees_affected} employees"
                            if notice.employees_affected is not None
                            else ""
                        )
                        + ")"
                    ),
                    name=f"{notice.company} WARN notice",
                    start_at=start_at,
                    location=loc or notice.state,
                    organizer=notice.company,
                    url=notice.source_url,
                    identifiers={"state": notice.state},
                    labels=[
                        "statutory",
                        "warn_notice",
                        notice.state.lower(),
                        *(
                            [notice.layoff_type.casefold()]
                            if notice.layoff_type
                            else []
                        ),
                    ],
                    attributes={
                        "company": notice.company,
                        "city": notice.city,
                        "state": notice.state,
                        "notice_date": notice.notice_date,
                        "effective_date": notice.effective_date,
                        "employees_affected": notice.employees_affected,
                        "layoff_type": notice.layoff_type,
                    },
                )
            )

        note_parts = [
            "Covers state WARN Act portals for TX, CA, IN, MD, VA, WI, and IA. "
            "Other states are not yet read; an empty result does not rule out layoffs in "
            "uncovered states or below WARN reporting thresholds."
        ]
        if unavailable:
            note_parts.append(
                f"Temporarily unavailable during this query: {', '.join(sorted(unavailable))}."
            )

        return AdapterResult(
            primitives=primitives,
            data={
                "query": options.company_name,
                "state": options.state,
                "covered_states": list(COVERED_STATES),
                "queried_states": list(target_states),
                "unavailable_states": sorted(unavailable),
                "total_matches": total_matches,
                "returned_count": len(records),
                "note": " ".join(note_parts),
                "notices": cast(JsonValue, records),
            },
            source_urls=source_urls,
            upstream_status=200,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [WarnNoticesAdapter(settings, http)]
