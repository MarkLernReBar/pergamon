"""Contractors ranked by the building permits a city issued to them, starting with Austin.

Austin publishes every construction permit with the company that holds it. The city adds all
permits up itself, so a count is complete. Its table also names people, whom this never asks for.

Two columns mislead. ``housing_units`` repeats the size of a whole complex on the permit of every
carport and dumpster enclosure, so homes are counted only on new residential buildings with floor
space for them. The value of a job is often missing, and one permit can carry a value of billions,
so values are never added up.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Organization, Primitive
from pergamon.providers.rental_managers import _kind

HOST = "data.austintexas.gov"
TABLE = "3syk-w9eu"
CAPABILITY = "contractors.permits"
LICENSE = "City of Austin open data, public domain"
ATTRIBUTION = "City of Austin, Development Services Department"
_PROVIDER = "business-licenses"
# The city writes about 13,000 contractor names in ten years. Names of one company are joined here.
_MOST_NAMES = 20_000
_TIMEOUT_SECONDS = 60.0

Permit = Literal["building", "electrical", "mechanical", "plumbing", "driveway"]
_PERMITS: dict[str, str] = {
    "building": "BP",
    "electrical": "EP",
    "mechanical": "MP",
    "plumbing": "PP",
    "driveway": "DS",
}
# 101 to 106 are houses, second homes on a lot and apartment buildings.
_HOMES = (
    "work_class = 'New' and ("
    + " or ".join(f"permit_class like '%- 10{number}%'" for number in range(1, 7))
    + ") and total_new_add_sqft >= 300 * housing_units"
)
_TRADE = re.compile(
    r"(?i)\b(?:build\w*|design\w*|homes?|construct\w*|contract\w*|pools?|remodel\w*|roofing|"
    r"electric\w*|plumbing|air|mechanical|renovat\w*|restor\w*)\b"
)
# Permits that never led to work.
_VOID = ("VOID", "Withdrawn", "Cancelled", "Cancelled - Contractor Required", "Denied")
Facts = dict[str, JsonValue]


class PermitContractors(BaseModel, extra="forbid", str_strip_whitespace=True):
    """Rank contractors by permits, or list the permits of one."""

    city: Literal["austin"] = "austin"
    contractor: str | None = Field(
        default=None,
        min_length=3,
        max_length=100,
        description="Part of a company name. The answer then lists its permits, newest first.",
    )
    permit: Permit = Field(
        default="building", description="Trades hold their own permits, such as electrical."
    )
    property_class: Literal["residential", "commercial"] | None = None
    work: Literal["new", "remodel", "repair", "addition", "demolition", "shell"] | None = Field(
        default=None, description="new is a new building."
    )
    issued_from: date | None = Field(default=None, description="Default is one year ago.")
    issued_to: date | None = None
    zip_code: str | None = Field(default=None, pattern=r"^\d{5}$")
    min_permits: int | None = Field(default=None, ge=1, le=100_000)
    max_permits: int | None = Field(default=None, ge=1, le=100_000)
    sort: Literal["permits", "new_homes", "new_square_feet"] = "permits"
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)

    @model_validator(mode="after")
    def check_ranges(self) -> PermitContractors:
        if self.issued_from and self.issued_to and self.issued_from > self.issued_to:
            raise ValueError("issued_from is later than issued_to")
        if self.min_permits and self.max_permits and self.min_permits > self.max_permits:
            raise ValueError("min_permits is larger than max_permits")
        if self.contractor and len(re.findall(r"[A-Za-z0-9]", self.contractor)) < 2:
            raise ValueError("contractor needs at least two letters or digits of the name")
        return self


_WORK = {
    "new": "work_class = 'New'",
    "remodel": "work_class like '%Remodel%'",
    "repair": "work_class = 'Repair'",
    "addition": "work_class like 'Addition%'",
    "demolition": "work_class like '%Demo%'",
    "shell": "work_class = 'Shell'",
}


def _clean(name: str) -> str:
    """Offices of one company are marked, such as Example Builders ***MAIN***."""
    name = re.sub(r"\*+\s*[A-Z]*\s*\**|\((?:MAIN|main|Main)\)", " ", name)
    return " ".join(name.split()).strip(" -,")


def _key(name: str) -> str:
    words = re.findall(r"[a-z0-9]+", _clean(name).casefold().replace("'", "").replace("&", " and "))
    while len(words) > 1 and words[-1] in {"llc", "inc", "lp", "ltd", "co", "corp", "company"}:
        words.pop()
    return " ".join(words)


def _is_person(name: str) -> bool:
    return _kind(_clean(name), person_field=False) == "person" and not _TRADE.search(name)


def _whole(value: JsonValue) -> int:
    try:
        return round(float(str(value))) if value not in (None, "") else 0
    except ValueError as exc:
        raise UpstreamError("Austin sent text where a number belongs") from exc


def _sums(rows: Sequence[Mapping[str, JsonValue]]) -> list[Facts]:
    """One row for each company, from one row for each way its name is written."""
    groups: dict[str, list[Mapping[str, JsonValue]]] = defaultdict(list)
    for row in rows:
        if key := _key(str(row.get("name") or "")):
            groups[key].append(row)
    companies = []
    for written in groups.values():
        written.sort(key=lambda row: -_whole(row["permits"]))
        companies.append(
            {
                "contractor": _clean(str(written[0]["name"])),
                "permits": sum(_whole(row["permits"]) for row in written),
                "new_homes": sum(_whole(row.get("new_homes")) for row in written),
                "new_square_feet": sum(_whole(row.get("new_square_feet")) for row in written),
                "newest_permit": max(str(row.get("newest") or "")[:10] for row in written),
                "written_as": cast(JsonValue, sorted({str(row["name"]) for row in written})[:10]),
            }
        )
    return cast(list[Facts], companies)


class PermitTable:
    """The search over the city's table. ``BusinessLicensesAdapter`` offers it."""

    descriptor = CapabilityDescriptor(
        id=CAPABILITY,
        summary=(
            "Rank contractors, home builders and trades by the building permits the City of "
            "Austin, Texas issued to them, with new homes and square feet, or list the permits of "
            "one contractor."
        ),
        input_model=PermitContractors,
    )

    def __init__(self, http: HttpGateway) -> None:
        self._http = http

    async def _ask(self, **clauses: str | int) -> tuple[list[dict[str, JsonValue]], str]:
        result = await self._http.get(
            f"https://{HOST}/resource/{TABLE}.json",
            allowed_hosts=(HOST,),
            params={f"${name}": value for name, value in clauses.items()},
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(result, provider=_PROVIDER)
        rows = result.json()
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise UpstreamError("Austin did not send the expected permits")
        return cast(list[dict[str, JsonValue]], rows), result.source_url()

    async def search(self, options: PermitContractors) -> AdapterResult:
        start = options.issued_from or datetime.now(UTC).date() - timedelta(days=365)
        clauses = [
            f"permittype = '{_PERMITS[options.permit]}'",
            f"issue_date >= '{start.isoformat()}'",
            f"status_current not in ({', '.join(repr(status) for status in _VOID)})",
        ]
        if options.issued_to:
            clauses.append(f"issue_date < '{options.issued_to + timedelta(days=1)}'")
        if options.property_class:
            clauses.append(f"permit_class_mapped = '{options.property_class.title()}'")
        if options.work:
            clauses.append(_WORK[options.work])
        if options.zip_code:
            clauses.append(f"original_zip = '{options.zip_code}'")
        period: Facts = {
            "city": "Austin, Texas",
            "permit": options.permit,
            "issued_from": start.isoformat(),
            "issued_to": options.issued_to.isoformat() if options.issued_to else None,
        }
        if options.contractor:
            return await self._permits(options, clauses, period)
        return await self._ranked(options, clauses, period)

    async def _ranked(
        self, options: PermitContractors, clauses: list[str], period: Facts
    ) -> AdapterResult:
        rows, url = await self._ask(
            select=(
                "contractor_company_name as name, count(*) as permits, "
                f"sum(case({_HOMES}, housing_units, true, 0)) as new_homes, "
                "sum(case(work_class = 'New', total_new_add_sqft, true, 0)) as new_square_feet, "
                "max(issue_date) as newest"
            ),
            where=" and ".join(clauses),
            group="contractor_company_name",
            order="permits desc, name",
            limit=_MOST_NAMES,
        )
        if len(rows) >= _MOST_NAMES:
            raise UpstreamError("Austin names too many contractors. Use a shorter period.")
        if any("permits" not in row for row in rows):
            raise UpstreamError("Austin's permits no longer have the expected columns")
        companies = [
            company
            for company in _sums(rows)
            if not _is_person(str(company["contractor"]))
            and (options.min_permits or 1) <= cast(int, company["permits"])
            and (not options.max_permits or cast(int, company["permits"]) <= options.max_permits)
        ]
        companies.sort(key=lambda one: (-cast(int, one[options.sort]), str(one["contractor"])))
        page = companies[options.offset : options.offset + options.limit]
        end = options.offset + len(page)
        return AdapterResult(
            data={
                **period,
                "contractors": cast(JsonValue, page),
                "count": len(page),
                "total": len(companies),
                "permits_without_a_company": sum(
                    _whole(row["permits"]) for row in rows if not row.get("name")
                ),
                "note": "Counts are permits inside Austin, not all work of the company. One "
                "building can need several permits. A permit shows approval, not that work has "
                "started. Withdrawn and void permits are left out. Companies are joined when "
                "their names differ only in punctuation or legal form. Contractors who are private "
                "people are left out. new_homes counts homes in new residential buildings.",
            },
            primitives=[_organization(company, period) for company in page],
            source_urls=[f"https://{HOST}/d/{TABLE}", url],
            page=Page(total=len(companies), next_cursor=str(end) if end < len(companies) else None),
            license=LICENSE,
            attribution=ATTRIBUTION,
        )

    async def _permits(
        self, options: PermitContractors, clauses: list[str], period: Facts
    ) -> AdapterResult:
        name = str(options.contractor).upper().replace("'", "''").replace("%", "")
        clauses.append(f"upper(contractor_company_name) like '%{name}%'")
        columns = (
            "permit_number contractor_company_name contractor_trade issue_date status_current "
            "permit_class_mapped work_class description original_address1 original_zip "
            "housing_units total_new_add_sqft total_job_valuation link"
        ).split()
        where = " and ".join(clauses)
        counted, _ = await self._ask(select="count(*) as permits", where=where)
        rows, url = await self._ask(
            select=", ".join(columns),
            where=where,
            order="issue_date desc, permit_number",
            limit=options.limit,
            offset=options.offset,
        )
        if len(counted) != 1 or any("permit_number" not in row for row in rows):
            raise UpstreamError("Austin's permits no longer have the expected columns")
        total = _whole(counted[0].get("permits"))
        permits = [
            _permit(row)
            for row in rows
            if not _is_person(str(row.get("contractor_company_name") or ""))
        ]
        end = options.offset + len(rows)
        found = sorted({str(permit["contractor"]) for permit in permits})
        return AdapterResult(
            data={
                **period,
                "permits": cast(JsonValue, permits),
                "count": len(permits),
                "total": total,
                "note": "job_value_usd is what the applicant wrote and is often missing or "
                "wrong. homes_in_building is the size of the whole building or complex, also on a "
                "permit for its carport or for one remodelled home, so do not add it up.",
            },
            primitives=[_organization({"contractor": company}, period) for company in found],
            source_urls=[f"https://{HOST}/d/{TABLE}", url],
            page=Page(total=total, next_cursor=str(end) if end < total else None),
            license=LICENSE,
            attribution=ATTRIBUTION,
        )


def _permit(row: Mapping[str, JsonValue]) -> Facts:
    link = row.get("link")
    facts: Facts = {
        "permit_number": row["permit_number"],
        "contractor": _clean(str(row.get("contractor_company_name") or "")),
        "trade": row.get("contractor_trade"),
        "issued": str(row.get("issue_date") or "")[:10],
        "status": row.get("status_current"),
        "property_class": row.get("permit_class_mapped"),
        "work": row.get("work_class"),
        "description": str(row.get("description") or "")[:300],
        "address": row.get("original_address1"),
        "zip_code": row.get("original_zip"),
        "homes_in_building": _whole(row.get("housing_units")),
        "new_square_feet": _whole(row.get("total_new_add_sqft")),
        "job_value_usd": _whole(row.get("total_job_valuation")),
        "record_url": link.get("url") if isinstance(link, dict) else None,
    }
    return {name: value for name, value in facts.items() if value not in (None, "", 0)}


def _organization(facts: Facts, period: Facts) -> Primitive:
    name = str(facts["contractor"])
    count = facts.get("permits")
    return Organization(
        id=f"{_PROVIDER}:austin-permits:{_key(name).replace(' ', '-')}",
        provider=_PROVIDER,
        title=name,
        name=name,
        industry="Construction",
        url=f"https://{HOST}/d/{TABLE}",
        summary=f"{count:,} {period['permit']} permits in Austin since {period['issued_from']}."
        if isinstance(count, int)
        else None,
        attributes={**period, **facts},
    )
