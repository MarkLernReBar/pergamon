"""OSHA inspections, violations and fines from the open data API of the US Labor Department.

The API needs a free key. It is written from the published API guide and field list. It states no
total, so a full page means that more rows may follow.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    InvalidOptions,
    ProviderNotConfigured,
    ResourceNotFound,
    UpstreamError,
    UpstreamRejected,
)
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Event, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object

HOST = "apiprod.dol.gov"
_API = f"https://{HOST}/v4/get/OSHA/{{table}}/json"
_PORTAL = "https://data.dol.gov/datasets"
_RECORD = "https://www.osha.gov/ords/imis/establishment.inspection_detail?id="
_MOST_VIOLATIONS = 5_000

Json = dict[str, JsonValue]
Reason = Literal[
    "accident",
    "complaint",
    "referral",
    "monitoring",
    "variance",
    "follow_up",
    "related",
    "planned",
    "program_related",
    "other",
    "death_or_catastrophe",
    "emphasis_program",
]
_REASONS: dict[str, Reason] = {
    "A": "accident",
    "B": "complaint",
    "C": "referral",
    "D": "monitoring",
    "E": "variance",
    "F": "follow_up",
    "G": "related",
    "H": "planned",
    "I": "program_related",
    "J": "other",
    "K": "other",
    "L": "other",
    "M": "death_or_catastrophe",
    "N": "emphasis_program",
}
_SCOPES = {"A": "complete", "B": "partial", "C": "records_only", "D": "no_inspection"}
_OWNERS = {"A": "private", "B": "local_government", "C": "state_government", "D": "federal_agency"}
_KINDS = {
    "S": "serious",
    "O": "other_than_serious",
    "W": "willful",
    "R": "repeat",
    "U": "unclassified",
}
_INSPECTION_FIELDS = (
    "activity_nr estab_name site_address site_city site_state site_zip owner_type safety_hlth "
    "naics_code sic_code insp_type insp_scope nr_in_estab open_date close_case_date"
).split()
_VIOLATION_FIELDS = (
    "activity_nr citation_id delete_flag standard viol_type issuance_date abate_date "
    "current_penalty initial_penalty contest_date final_order_date nr_instances nr_exposed"
).split()


class InspectionSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    company: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="Words in the name of the inspected site. Leave out Inc and LLC.",
    )
    state: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$", description="Two letters.")
    city: str | None = Field(default=None, min_length=2, max_length=60)
    zip_code: str | None = Field(default=None, pattern=r"^\d{5}$")
    naics: str | None = Field(
        default=None,
        pattern=r"^\d{2,6}$",
        description="Trade, by industry code or its first digits. 238 is all trade contractors.",
    )
    reason: Reason | None = Field(default=None, description="Why OSHA came.")
    opened_from: date | None = Field(
        default=None, description="Only inspections that started on or after this date."
    )
    opened_to: date | None = Field(
        default=None, description="Only inspections that started on or before this date."
    )
    limit: int = Field(default=20, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=10_000)

    @model_validator(mode="after")
    def check(self) -> InspectionSearch:
        if not any((self.company, self.state, self.city, self.zip_code, self.naics)):
            raise ValueError("Give a company, state, city, zip_code or naics")
        if self.opened_from and self.opened_to and self.opened_from > self.opened_to:
            raise ValueError("opened_from is after opened_to")
        if self.company and not _words(self.company):
            raise ValueError("company needs a letter or a digit")
        return self


class InspectionGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    inspection_number: str = Field(
        pattern=r"^\d{1,12}$", description="OSHA activity number, from inspections.search."
    )


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+(?:['&-][^\W_]+)*", text)


def _is(field: str, value: str) -> Json:
    return {"field": field, "operator": "eq", "value": value}


def _any_case(field: str, value: str, pattern: str | None = None) -> Json:
    """Old rows are in capitals and new ones are not. The guide does not say if case counts."""
    forms = dict.fromkeys((value.upper(), value.title(), value.lower(), value))
    return {
        "or": [
            {
                "field": field,
                "operator": "like" if pattern else "eq",
                "value": pattern.format(form) if pattern else form,
            }
            for form in forms
        ]
    }


def _filters(options: InspectionSearch) -> Json:
    parts: list[JsonValue] = []
    for word in _words(options.company or ""):
        parts.append(_any_case("estab_name", word, "%{}%"))
    if options.state:
        parts.append(_is("site_state", options.state.upper()))
    if options.city:
        parts.append(_any_case("site_city", options.city))
    if options.zip_code:
        parts.append(_is("site_zip", options.zip_code))
    if options.naics:
        whole = len(options.naics) == 6
        parts.append(
            _is("naics_code", options.naics)
            if whole
            else {"field": "naics_code", "operator": "like", "value": f"{options.naics}%"}
        )
    if options.reason:
        codes = [code for code, name in _REASONS.items() if name == options.reason]
        parts.append({"or": [_is("insp_type", code) for code in codes]})
    # The API has only greater than and less than.
    if options.opened_from:
        day = options.opened_from - timedelta(days=1)
        parts.append({"field": "open_date", "operator": "gt", "value": day.isoformat()})
    if options.opened_to:
        day = options.opened_to + timedelta(days=1)
        parts.append({"field": "open_date", "operator": "lt", "value": day.isoformat()})
    return {"and": parts}


def _text(value: JsonValue | None) -> str | None:
    text = " ".join(str(value).split()) if value is not None else ""
    return text or None


def _day(value: JsonValue | None) -> str | None:
    text = _text(value)
    return text[:10] if text and re.match(r"\d{4}-\d\d-\d\d", text) else None


def _number(value: JsonValue | None) -> float | None:
    try:
        return float(str(value).replace(",", "")) if value not in (None, "") else None
    except ValueError as exc:
        raise UpstreamError("The Labor Department sent a fine that is not a number") from exc


def rule(standard: str | None) -> str | None:
    """19101030 G02 is 29 CFR 1910.1030. The general duty clause has no rule number."""
    if not standard:
        return None
    if re.match(r"5A0*1", standard.replace(" ", "")):
        return "OSH Act section 5(a)(1), general duty clause"
    found = re.match(r"(19\d\d)(\d{4})(?:\s|$)", standard)
    return f"29 CFR {found[1]}.{int(found[2])}" if found else None


def _violation(row: Json) -> Json:
    standard = _text(row.get("standard"))
    return {
        "citation": _text(row.get("citation_id")),
        "type": _KINDS.get(str(row.get("viol_type") or "")),
        "standard": standard,
        "rule": rule(standard),
        "issued": _day(row.get("issuance_date")),
        "fix_by": _day(row.get("abate_date")),
        "fine_usd": _number(row.get("current_penalty")),
        "first_fine_usd": _number(row.get("initial_penalty")),
        "contested": _day(row.get("contest_date")),
        "final": _day(row.get("final_order_date")),
        "instances": row.get("nr_instances"),
        "people_exposed": row.get("nr_exposed"),
    }


def _inspection(row: Json, violations: list[Json]) -> Json:
    number, name = _text(row.get("activity_nr")), _text(row.get("estab_name"))
    if not number or not name:
        raise UpstreamError("An OSHA inspection has no number or name")
    kinds = [str(v["type"]) for v in violations if v["type"]]
    return {
        "inspection_number": number,
        "company": name,
        "street": _text(row.get("site_address")),
        "city": _text(row.get("site_city")),
        "state": _text(row.get("site_state")),
        "zip": _text(row.get("site_zip")),
        "owner": _OWNERS.get(str(row.get("owner_type") or "")),
        "naics": None if row.get("naics_code") == "000000" else _text(row.get("naics_code")),
        "employees_at_site": _text(row.get("nr_in_estab")),
        "opened": _day(row.get("open_date")),
        "closed": _day(row.get("close_case_date")),
        "reason": _REASONS.get(str(row.get("insp_type") or "")),
        "scope": _SCOPES.get(str(row.get("insp_scope") or "")),
        "subject": {"S": "safety", "H": "health"}.get(str(row.get("safety_hlth") or "")),
        "violations": len(violations),
        "violations_by_type": {kind: kinds.count(kind) for kind in sorted(set(kinds))},
        "fines_usd": sum(cast(float, v["fine_usd"] or 0) for v in violations),
        "first_fines_usd": sum(cast(float, v["first_fine_usd"] or 0) for v in violations),
        "record_url": f"{_RECORD}{number}.015",
    }


def _event(row: Json) -> Event:
    name = f"OSHA inspection of {row['company']}"
    opened = row["opened"]
    return Event(
        id=f"osha-enforcement:{row['inspection_number']}",
        provider="osha-enforcement",
        title=name,
        name=name,
        summary=f"{row['violations']} violations, ${row['fines_usd']:,.0f} in fines",
        url=str(row["record_url"]),
        start_at=datetime.fromisoformat(str(opened)).replace(tzinfo=UTC) if opened else None,
        location=", ".join(str(row[k]) for k in ("street", "city", "state") if row[k]) or None,
        organizer="Occupational Safety and Health Administration",
        identifiers={"inspection_number": str(row["inspection_number"])},
        attributes=row,
    )


class OshaEnforcementAdapter(SourceAdapter):
    provider_id = "osha-enforcement"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._key = settings.dol_api_key
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"inspections.search", "inspections.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="OSHA inspections and fines",
            description=(
                "Workplace safety inspections by federal and state OSHA offices, with each "
                "violation and fine, by company, trade, place and date. Needs a free key."
            ),
            homepage=_PORTAL,
            license="US government work",
            attribution="US Department of Labor, Occupational Safety and Health Administration",
            capabilities=(
                CapabilityDescriptor(
                    id="inspections.search",
                    summary=(
                        "Which companies did OSHA inspect in this state or trade, how many "
                        "violations did it find and how much were the fines?"
                    ),
                    input_model=InspectionSearch,
                ),
                CapabilityDescriptor(
                    id="inspections.get",
                    summary=(
                        "Read one OSHA inspection with every violation, the safety rule, its "
                        "type and its fine."
                    ),
                    input_model=InspectionGet,
                ),
            ),
        )

    def check_configuration(self) -> None:
        self._configured_key()

    def _configured_key(self) -> str:
        if not self._key:
            raise ProviderNotConfigured(
                "OSHA inspections need a free key from the Labor Department. Register at "
                "https://data.dol.gov/registration and set the key in PERGAMON_DOL_API_KEY"
            )
        return self._key

    async def _read(
        self, table: str, fields: list[str], where: Json, limit: int, offset: int, sort_by: str
    ) -> list[Json]:
        response = await self._http.get(
            _API.format(table=table),
            params={
                "limit": limit,
                "offset": offset,
                "fields": ",".join(fields),
                "sort": "desc",
                "sort_by": sort_by,
                "filter_object": json.dumps(where, separators=(",", ":")),
                # The API reads the key only here. This address never leaves this method.
                "X-API-KEY": self._configured_key(),
            },
            allowed_hosts=(HOST,),
            timeout_seconds=60,
        )
        if response.status_code == 204:
            return []
        try:
            ensure_success(response, provider=self.provider_id)
        except UpstreamRejected as exc:
            if exc.upstream_status in (401, 403):
                raise InvalidOptions(
                    "The Labor Department refused the key. Check PERGAMON_DOL_API_KEY"
                ) from exc
            raise
        rows = [
            as_object(row)
            for row in as_list(as_object(response.json()).get("data"), context="OSHA rows")
        ]
        if any(not row.keys() >= {"activity_nr", fields[1]} for row in rows):
            raise UpstreamError("The Labor Department changed its OSHA table")
        return rows

    async def _violations(self, numbers: list[str]) -> dict[str, list[Json]]:
        if not numbers:
            return {}
        rows = await self._read(
            "violation",
            _VIOLATION_FIELDS,
            {"field": "activity_nr", "operator": "in", "value": cast(JsonValue, numbers)},
            _MOST_VIOLATIONS,
            0,
            "issuance_date",
        )
        if len(rows) >= _MOST_VIOLATIONS:
            raise InvalidOptions("These inspections have too many violations. Use a lower limit")
        found: dict[str, list[Json]] = defaultdict(list)
        for row in rows:
            number = str(row["activity_nr"])
            if number not in numbers:
                raise UpstreamError("The Labor Department did not apply the filters")
            if not row.get("delete_flag"):
                found[number].append(_violation(row))
        for one in found.values():
            one.sort(key=lambda v: str(v["citation"]))
        return found

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, InspectionSearch):
            return await self._search(options)
        if isinstance(options, InspectionGet):
            return await self._get(options)
        raise UpstreamError(f"Unsupported request: {capability_id}")

    async def _search(self, options: InspectionSearch) -> AdapterResult:
        rows = await self._read(
            "inspection",
            _INSPECTION_FIELDS,
            _filters(options),
            options.limit,
            options.offset,
            "open_date",
        )
        for row in rows:
            name = str(row.get("estab_name") or "").upper()
            if (options.state and row.get("site_state") != options.state.upper()) or any(
                word.upper() not in name for word in _words(options.company or "")
            ):
                raise UpstreamError("The Labor Department did not apply the filters")
        numbers = [str(row["activity_nr"]) for row in rows]
        violations = await self._violations(numbers)
        found = [_inspection(row, violations.get(str(row["activity_nr"]), [])) for row in rows]
        items: list[Primitive] = [_event(row) for row in found]
        more = len(rows) >= options.limit
        return AdapterResult(
            data={
                "inspections": cast(JsonValue, found),
                "count": len(found),
                "more_may_follow": more,
                "note": "fines_usd is what is due now and first_fines_usd is what OSHA first "
                "asked, before any appeal or settlement. OSHA can issue violations up to six "
                "months after a visit, so a new inspection without violations is not a clean one. "
                "A company name is a candidate, so check the address. The API gives no total.",
            },
            source_urls=[_PORTAL],
            primitives=items,
            page=Page(next_cursor=str(options.offset + len(rows)) if more else None),
        )

    async def _get(self, options: InspectionGet) -> AdapterResult:
        number = options.inspection_number.lstrip("0")
        rows = await self._read(
            "inspection", _INSPECTION_FIELDS, _is("activity_nr", number), 2, 0, "open_date"
        )
        if not rows:
            raise ResourceNotFound(f"OSHA has no inspection {number}")
        if len(rows) > 1 or str(rows[0]["activity_nr"]) != number:
            raise UpstreamError("The Labor Department did not apply the filters")
        violations = (await self._violations([number])).get(number, [])
        found = _inspection(rows[0], violations)
        return AdapterResult(
            data={
                "inspection": found,
                "violations": cast(JsonValue, violations),
                "note": "fine_usd is what is due now. A date in contested means that the company "
                "appealed. Deleted violations are left out.",
            },
            source_urls=[_PORTAL, str(found["record_url"])],
            primitives=[_event(found)],
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [OshaEnforcementAdapter(settings, http)]
