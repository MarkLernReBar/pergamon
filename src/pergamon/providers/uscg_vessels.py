"""U.S. Coast Guard vessel register search via CGMIX Port State Information Exchange (PSIX).

Queries the official U.S. Coast Guard Maritime Information Exchange (CGMIX) public PSIX
search at ``https://cgmix.uscg.mil/PSIX/PSIXSearch.aspx`` with zero API keys.

Returns vessel name, service status (Active, Inactive, Scrapped), USCG Official Number / VIN,
call sign, Hull Identification Number (HIN), service type (such as Towing Vessel, Freight
Barge, Tank Barge, Passenger (Inspected)), flag country, and build year.

USCG omits managing-owner PII from public PSIX queries for privacy; searching by a company
name matches fleet vessels carrying that name (for example, 'KIRBY', 'HORNBLOWER', 'MORAN').
Personal email fields are never requested or returned.
"""

from __future__ import annotations

import asyncio
import html
import math
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import cast

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Entity, Primitive
from pergamon.providers.base import SourceAdapter

HOST = "cgmix.uscg.mil"
_ALLOWED_HOSTS = (HOST,)
PSIX_SEARCH_URL = f"https://{HOST}/PSIX/PSIXSearch.aspx"
_TIMEOUT_SECONDS = 30.0
_MAX_PAGES = 5
_EXPECTED_HEADERS = (
    "Vessel Name",
    "Service Status",
    "VIN",
    "Call Sign",
    "HIN",
    "Service",
    "Flag",
    "Build Year",
)


@dataclass(frozen=True, slots=True)
class _FormState:
    viewstate: str
    viewstate_generator: str
    event_validation: str
    flags: dict[str, str]
    services: dict[str, str]


@dataclass(frozen=True, slots=True)
class _VesselRow:
    vessel_name: str
    service_status: str | None
    official_number: str | None
    call_sign: str | None
    hin: str | None
    service_type: str | None
    flag: str | None
    build_year: int | None


@dataclass(frozen=True, slots=True)
class _ParsedPage:
    rows: tuple[_VesselRow, ...]
    next_page_token: str | None
    has_more_pages: bool
    viewstate: str
    viewstate_generator: str
    event_validation: str


class VesselSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    vessel_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description=(
            "Vessel name or fleet operator keyword (for example, 'HORNBLOWER', 'KIRBY', "
            "or 'MORAN')."
        ),
    )
    official_number: str | None = Field(
        default=None,
        min_length=3,
        max_length=30,
        description="USCG Official Number, IMO number, or Vessel Identification Number (VIN).",
    )
    call_sign: str | None = Field(
        default=None,
        min_length=2,
        max_length=20,
        description="Vessel radio call sign (for example, 'WDJ6184').",
    )
    hin: str | None = Field(
        default=None,
        min_length=4,
        max_length=30,
        description="Hull Identification Number (HIN).",
    )
    service: str | None = Field(
        default=None,
        min_length=3,
        max_length=60,
        description=(
            "Optional USCG vessel service type (for example, 'Towing Vessel', 'Freight Barge', "
            "'Tank Barge', 'Passenger (Inspected)', 'Commercial Fishing Vessel', or "
            "'Offshore Supply Vessel')."
        ),
    )
    flag: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="Optional flag country name (for example, 'UNITED STATES').",
    )
    build_year: int | None = Field(
        default=None,
        ge=1850,
        le=2030,
        description="Optional four-digit vessel construction completion year.",
    )
    active_only: bool = Field(
        default=False,
        description="When true, keep only vessels whose Service Status is Active.",
    )
    limit: int = Field(
        default=20,
        ge=1,
        le=50,
        description="Maximum vessels to return (fetches up to 5 PSIX result pages).",
    )
    offset: int = Field(
        default=0,
        ge=0,
        le=40,
        description="Vessels to skip for paging within fetched PSIX pages.",
    )

    @model_validator(mode="after")
    def _require_query(self) -> VesselSearchInput:
        has_primary = any((self.vessel_name, self.official_number, self.call_sign, self.hin))
        if not has_primary and not (self.build_year and (self.service or self.flag)):
            raise ValueError(
                "Provide vessel_name, official_number, call_sign, or hin — or combine "
                "build_year with service or flag"
            )
        return self


def _clean_cell(raw: str) -> str | None:
    text = html.unescape(raw).replace("\xa0", " ")
    text = " ".join(text.split())
    return text or None


def _extract_hidden(document: str, field_id: str) -> str:
    esc = re.escape(field_id)
    pattern = rf'id="{esc}"[^>]*value="([^"]*)"|value="([^"]*)"[^>]*id="{esc}"'
    match = re.search(pattern, document, re.I)
    if not match:
        return ""
    return html.unescape(match.group(1) or match.group(2) or "")


def _parse_select_options(document: str, select_name: str) -> dict[str, str]:
    match = re.search(
        rf'<select[^>]*name="{re.escape(select_name)}"[^>]*>(.*?)</select>',
        document,
        re.S | re.I,
    )
    if not match:
        return {}
    options: dict[str, str] = {}
    for value, label in re.findall(
        r'<option[^>]*value="([^"]*)"[^>]*>([^<]*)</option>',
        match.group(1),
        re.I,
    ):
        cleaned = _clean_cell(label)
        if cleaned:
            options[cleaned.casefold()] = html.unescape(value)
    return options


def _parse_form_state(document: str) -> _FormState:
    viewstate = _extract_hidden(document, "__VIEWSTATE")
    event_validation = _extract_hidden(document, "__EVENTVALIDATION")
    viewstate_generator = _extract_hidden(document, "__VIEWSTATEGENERATOR")
    if not viewstate or "TextBoxVesselName" not in document:
        raise UpstreamError("USCG PSIX did not return the expected vessel search form")
    return _FormState(
        viewstate=viewstate,
        viewstate_generator=viewstate_generator,
        event_validation=event_validation,
        flags=_parse_select_options(document, "DropDownListFlag"),
        services=_parse_select_options(document, "DropDownListService"),
    )


def _match_dropdown(
    options: dict[str, str], query: str, *, field_name: str
) -> str:
    folded = " ".join(query.casefold().split())
    if folded in options:
        return options[folded]
    # Try normalized prefix/substring match (e.g. "US" -> "UNITED STATES").
    aliases = {"us": "united states", "usa": "united states", "u.s.": "united states"}
    aliased = aliases.get(folded, folded)
    if aliased in options:
        return options[aliased]
    matches = [val for label, val in options.items() if aliased in label]
    if len(matches) == 1:
        return matches[0]
    if matches:
        # Prefer starts-with match
        starts = [val for label, val in options.items() if label.startswith(aliased)]
        if starts:
            return starts[0]
        return matches[0]
    raise InvalidOptions(f"Unknown USCG PSIX {field_name}: {query!r}")


class _GridParser(HTMLParser):
    """Parse rows and pagination links from the ASP.NET GridViewPSIX table."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_grid = False
        self.table_depth = 0
        self.in_row = False
        self.in_cell = False
        self.current_cell: list[str] = []
        self.current_row: list[str] = []
        self.rows: list[list[str]] = []
        self.pager_tokens: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "table":
            if self.in_grid:
                self.table_depth += 1
            elif (attr_map.get("id") or "").lower() == "gridviewpsix":
                self.in_grid = True
                self.table_depth = 1
        elif self.in_grid and self.table_depth == 1 and tag == "tr":
            self.in_row = True
            self.current_row = []
        elif self.in_grid and self.table_depth == 1 and self.in_row and tag in ("td", "th"):
            self.in_cell = True
            self.current_cell = []
        elif self.in_grid and tag == "a":
            href = attr_map.get("href") or ""
            m = re.search(r"__doPostBack\('GridViewPSIX','(Page\$[^']+)'\)", href)
            if m:
                self.pager_tokens.append(m.group(1))

    def handle_endtag(self, tag: str) -> None:
        if not self.in_grid:
            return
        if tag == "table":
            self.table_depth -= 1
            if self.table_depth == 0:
                self.in_grid = False
        elif self.table_depth == 1 and tag in ("td", "th") and self.in_cell:
            self.current_row.append("".join(self.current_cell))
            self.in_cell = False
        elif self.table_depth == 1 and tag == "tr" and self.in_row:
            if self.current_row:
                self.rows.append(self.current_row)
            self.in_row = False

    def handle_data(self, data: str) -> None:
        if self.in_cell:
            self.current_cell.append(data)


def _parse_results_page(document: str, *, current_page: int) -> _ParsedPage:
    if "TextBoxVesselName" not in document and "GridViewPSIX" not in document:
        raise UpstreamError("USCG PSIX did not return a recognizable vessel search response")

    parser = _GridParser()
    parser.feed(document)

    viewstate = _extract_hidden(document, "__VIEWSTATE")
    event_validation = _extract_hidden(document, "__EVENTVALIDATION")
    viewstate_generator = _extract_hidden(document, "__VIEWSTATEGENERATOR")

    if not parser.rows:
        # Legitimate zero-match response from PSIX still renders the search form.
        return _ParsedPage(
            rows=(),
            next_page_token=None,
            has_more_pages=False,
            viewstate=viewstate,
            viewstate_generator=viewstate_generator,
            event_validation=event_validation,
        )

    header = tuple(_clean_cell(cell) or "" for cell in parser.rows[0])
    if len(header) < len(_EXPECTED_HEADERS) or header[:3] != _EXPECTED_HEADERS[:3]:
        raise UpstreamError("USCG PSIX returned an unexpected results table layout")

    vessels: list[_VesselRow] = []
    for raw_row in parser.rows[1:]:
        if len(raw_row) < len(_EXPECTED_HEADERS):
            continue
        cells = [_clean_cell(cell) for cell in raw_row[: len(_EXPECTED_HEADERS)]]
        name = cells[0]
        if not name:
            continue
        build_year: int | None = None
        if cells[7] and cells[7].isdigit():
            build_year = int(cells[7])
        vessels.append(
            _VesselRow(
                vessel_name=name,
                service_status=cells[1],
                official_number=cells[2],
                call_sign=cells[3],
                hin=cells[4],
                service_type=cells[5],
                flag=cells[6],
                build_year=build_year,
            )
        )

    next_target = f"Page${current_page + 1}"
    next_token = next_target if next_target in parser.pager_tokens else None
    if next_token is None and "Page$Next" in parser.pager_tokens:
        next_token = "Page$Next"
    return _ParsedPage(
        rows=tuple(vessels),
        next_page_token=next_token,
        has_more_pages=next_token is not None,
        viewstate=viewstate,
        viewstate_generator=viewstate_generator,
        event_validation=event_validation,
    )


class UscgVesselsAdapter(SourceAdapter):
    provider_id = "uscg-vessels"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="USCG PSIX Vessel Directory",
            description=(
                "Search the U.S. Coast Guard Maritime Information Exchange (CGMIX) Port State "
                "Information Exchange (PSIX) vessel database by vessel or fleet name, official "
                "number, call sign, hull ID, service type, flag country, or build year."
            ),
            homepage=PSIX_SEARCH_URL,
            license="U.S. Government public domain (U.S. Coast Guard CGMIX / PSIX)",
            attribution="U.S. Coast Guard (CGMIX PSIX)",
            capabilities=(
                CapabilityDescriptor(
                    id="vessels.search",
                    summary=(
                        "Search USCG documented and inspected vessels by name, official number, "
                        "call sign, hull ID, service type, flag, or build year."
                    ),
                    input_model=VesselSearchInput,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"vessels.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "vessels.search" and isinstance(options, VesselSearchInput):
            return await self._search(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: VesselSearchInput) -> AdapterResult:
        get_result = await self._http.get(
            PSIX_SEARCH_URL,
            allowed_hosts=_ALLOWED_HOSTS,
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(get_result, provider=self.provider_id)
        form_state = await asyncio.to_thread(_parse_form_state, get_result.text)

        flag_value = (
            _match_dropdown(form_state.flags, options.flag, field_name="flag")
            if options.flag
            else "ALL"
        )
        service_value = (
            _match_dropdown(form_state.services, options.service, field_name="service")
            if options.service
            else "ALL"
        )

        form: dict[str, str] = {
            "__VIEWSTATE": form_state.viewstate,
            "__VIEWSTATEGENERATOR": form_state.viewstate_generator,
            "__EVENTVALIDATION": form_state.event_validation,
            "TextBoxVesselName": options.vessel_name or "",
            "TextBoxVesselNumber": options.official_number or "",
            "TextBoxVesselHIN": options.hin or "",
            "TextBoxVesselCallSign": options.call_sign or "",
            "TextBoxVesselYear": str(options.build_year) if options.build_year else "",
            "DropDownListFlag": flag_value,
            "DropDownListService": service_value,
            "ButtonSearch": "Search",
        }

        post_result = await self._http.post_form(
            PSIX_SEARCH_URL,
            allowed_hosts=_ALLOWED_HOSTS,
            form=form,
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(post_result, provider=self.provider_id)

        parsed = await asyncio.to_thread(_parse_results_page, post_result.text, current_page=1)
        all_rows: list[_VesselRow] = list(parsed.rows)
        pages_fetched = 1
        needed = options.offset + options.limit
        extra_pages = 2 if options.active_only else 0
        max_pages = min(_MAX_PAGES, max(1, math.ceil(needed / 10)) + extra_pages)

        while (
            parsed.next_page_token
            and pages_fetched < max_pages
            and (
                len(
                    [
                        r
                        for r in all_rows
                        if not options.active_only or r.service_status == "Active"
                    ]
                )
                < needed
            )
            and parsed.viewstate
        ):
            pages_fetched += 1
            next_form = {
                "__EVENTTARGET": "GridViewPSIX",
                "__EVENTARGUMENT": parsed.next_page_token,
                "__VIEWSTATE": parsed.viewstate,
                "__VIEWSTATEGENERATOR": parsed.viewstate_generator,
                "__EVENTVALIDATION": parsed.event_validation,
                "TextBoxVesselName": options.vessel_name or "",
                "TextBoxVesselNumber": options.official_number or "",
                "TextBoxVesselHIN": options.hin or "",
                "TextBoxVesselCallSign": options.call_sign or "",
                "TextBoxVesselYear": str(options.build_year) if options.build_year else "",
                "DropDownListFlag": flag_value,
                "DropDownListService": service_value,
            }
            next_res = await self._http.post_form(
                PSIX_SEARCH_URL,
                allowed_hosts=_ALLOWED_HOSTS,
                form=next_form,
                timeout_seconds=_TIMEOUT_SECONDS,
            )
            ensure_success(next_res, provider=self.provider_id)
            parsed = await asyncio.to_thread(
                _parse_results_page, next_res.text, current_page=pages_fetched
            )
            if not parsed.rows:
                break
            all_rows.extend(parsed.rows)

        filtered = [
            row
            for row in all_rows
            if not options.active_only or (row.service_status or "").casefold() == "active"
        ]
        window = filtered[options.offset : options.offset + options.limit]
        end = options.offset + len(window)

        vessels_out: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for idx, row in enumerate(window, options.offset + 1):
            record: dict[str, JsonValue] = {
                "vessel_name": row.vessel_name,
                "service_status": row.service_status,
                "official_number": row.official_number,
                "call_sign": row.call_sign,
                "hin": row.hin,
                "service_type": row.service_type,
                "flag": row.flag,
                "build_year": row.build_year,
            }
            cleaned: dict[str, JsonValue] = {k: v for k, v in record.items() if v is not None}
            vessels_out.append(cleaned)
            identifiers: dict[str, str] = {}
            if row.official_number:
                identifiers["uscg_vin"] = row.official_number
            if row.call_sign:
                identifiers["call_sign"] = row.call_sign
            if row.hin:
                identifiers["hin"] = row.hin
            slug = row.vessel_name.lower().replace(" ", "_")
            primitives.append(
                Entity(
                    id=f"{self.provider_id}:vessel:{row.official_number or idx}:{slug}",
                    provider=self.provider_id,
                    title=row.vessel_name,
                    name=row.vessel_name,
                    entity_type="vessel",
                    url=PSIX_SEARCH_URL,
                    summary=(
                        f"{row.vessel_name} ({row.service_type or 'Vessel'}, "
                        f"{row.service_status or 'Unknown status'}, flag {row.flag or 'Unknown'})."
                    ),
                    identifiers=identifiers,
                    attributes=cleaned,
                )
            )

        has_more = parsed.has_more_pages or end < len(filtered)
        return AdapterResult(
            data={
                "vessels": cast(JsonValue, vessels_out),
                "count": len(vessels_out),
                "pages_fetched": pages_fetched,
                "has_more_pages": has_more,
                "note": (
                    "Reads the official U.S. Coast Guard CGMIX PSIX register. USCG omits "
                    "managing-owner names from public PSIX queries for privacy; operator "
                    "searches match words in vessel names (such as Kirby or Hornblower) and "
                    "represent a floor, not a legal ownership count."
                ),
            },
            source_urls=[PSIX_SEARCH_URL],
            page=Page(
                next_cursor=str(end) if has_more else None,
                total=None if parsed.has_more_pages else len(filtered),
            ),
            primitives=primitives,
            license="U.S. Government public domain (U.S. Coast Guard CGMIX / PSIX)",
            attribution="U.S. Coast Guard (CGMIX PSIX)",
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [UscgVesselsAdapter(http)]
