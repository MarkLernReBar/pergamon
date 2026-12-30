"""Contractors ranked by the building permits a city issued to them.

``city_permit_tables`` describes every city but Austin, whose table is richer and is read here.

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

from pergamon.company_names import (
    CANDIDATE_NOTE,
    MATCHES,
    WantedName,
    core_words,
    full_words,
    name_words,
)
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Organization, Primitive
from pergamon.providers.city_permit_tables import (
    CITIES,
    City,
    chicago_columns,
    chicago_contractors,
)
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
CityName = Literal[
    "austin",
    "chicago",
    "new-york",
    "new-orleans",
    "mesa",
    "seattle",
    "cook-county-suburbs",
]
_MOST_PERMITS = 5_000
_PAGE_ROWS = 10_000
_PAGES = 10


class PermitContractors(BaseModel, extra="forbid", str_strip_whitespace=True):
    """Rank contractors by permits, or list the permits of one."""

    city: CityName = Field(
        default="austin", description="cook-county-suburbs has demolition permits only."
    )
    contractor: str | None = Field(
        default=None,
        min_length=3,
        max_length=100,
        description="Company name. The answer then lists its permits, the nearest name first.",
    )
    permit: Permit = Field(
        default="building", description="Trades hold their own permits, such as electrical."
    )
    property_class: Literal["residential", "commercial"] | None = None
    work: Literal["new", "remodel", "repair", "addition", "demolition", "shell"] | None = Field(
        default=None, description="new is a new building. Not every city marks each kind."
    )
    issued_from: date | None = Field(default=None, description="Default is one year ago.")
    issued_to: date | None = None
    zip_code: str | None = Field(default=None, pattern=r"^\d{5}$")
    min_permits: int | None = Field(default=None, ge=1, le=100_000)
    max_permits: int | None = Field(default=None, ge=1, le=100_000)
    sort: Literal["permits", "new_homes", "new_square_feet"] = Field(
        default="permits", description="Homes and square feet are counted for Austin only."
    )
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
        if self.city != "austin" and self.sort != "permits":
            raise ValueError("Only Austin counts new homes and square feet. Set sort to permits")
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
    """One key for BROS and BROTHERS, L.L.C. and no ending, and & and AND."""
    return " ".join(full_words(core_words(name_words(_clean(name))))).casefold()


def _is_person(name: str) -> bool:
    return _kind(_clean(name), person_field=False) == "person" and not _TRADE.search(name)


def _is_unclear(name: str) -> bool:
    """Two to four plain words without a word of a trade or a legal form can be a person."""
    words = _clean(name).split()
    return (
        2 <= len(words) <= 4
        and _kind(_clean(name), person_field=False) == "unclear"
        and not _TRADE.search(name)
        and all(word.strip(".,").isalpha() for word in words)
    )


def _whole(value: JsonValue) -> int:
    try:
        return round(float(str(value))) if value not in (None, "") else 0
    except ValueError as exc:
        raise UpstreamError("The city sent text where a number belongs") from exc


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
            "Which contractors pulled the most building or demolition permits in Chicago, New "
            "York City, Austin, New Orleans, Mesa or Seattle this year? Or list the "
            "permits of one contractor."
        ),
        input_model=PermitContractors,
    )

    def __init__(self, http: HttpGateway) -> None:
        self._http = http

    async def _ask(
        self, host: str = HOST, table: str = TABLE, city: str = "Austin", **clauses: str | int
    ) -> tuple[list[dict[str, JsonValue]], str]:
        result = await self._http.get(
            f"https://{host}/resource/{table}.json",
            allowed_hosts=(host,),
            params={f"${name}": value for name, value in clauses.items()},
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(result, provider=_PROVIDER)
        rows = result.json()
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise UpstreamError(f"{city} did not send the expected permits")
        return cast(list[dict[str, JsonValue]], rows), result.source_url()

    async def search(self, options: PermitContractors) -> AdapterResult:
        start = options.issued_from or datetime.now(UTC).date() - timedelta(days=365)
        if options.city != "austin":
            return await self._elsewhere(CITIES[options.city], options, start)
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
        wanted = WantedName(str(options.contractor))
        column = "contractor_company_name"
        columns = (
            "permit_number contractor_company_name contractor_trade issue_date status_current "
            "permit_class_mapped work_class description original_address1 original_zip "
            "housing_units total_new_add_sqft total_job_valuation link"
        ).split()
        rows, url = await self._ask(
            select=", ".join(columns),
            where=" and ".join([*clauses, wanted.sql(column)]),
            order="issue_date desc, permit_number",
            limit=_MOST_PERMITS,
        )
        if any("permit_number" not in row for row in rows):
            raise UpstreamError("Austin's permits no longer have the expected columns")
        fits = _nearest(wanted, [(str(row.get(column) or ""), row) for row in rows])
        return _listed(
            options,
            period,
            [_permit(row) | {"name_match": match} for _, match, row in fits],
            len(rows) >= _MOST_PERMITS,
            [f"https://{HOST}/d/{TABLE}", url],
            "homes_in_building is the size of the whole building or complex, also on a permit for "
            "its carport or for one remodelled home, so do not add it up.",
            LICENSE,
            ATTRIBUTION,
        )

    # Other cities

    async def _elsewhere(
        self, city: City, options: PermitContractors, start: date
    ) -> AdapterResult:
        clauses = [f"{city.issued} >= '{start.isoformat()}'", city.always]
        if options.issued_to:
            clauses.append(f"{city.issued} < '{options.issued_to + timedelta(days=1)}'")
        for name, value, known in (
            ("permit", options.permit, city.permits),
            ("work", options.work, city.work),
            ("property_class", options.property_class, city.classes),
        ):
            if value is None:
                continue
            if value not in known:
                choices = f"Choose {', '.join(known)}" if known else f"Leave out {name}"
                raise InvalidOptions(
                    f"The permits of {city.label} do not show {name} {value}. {choices}"
                )
            clauses.append(known[value])
        if options.zip_code:
            if not city.zip_code:
                raise InvalidOptions(f"The permits of {city.label} have no ZIP code to filter by")
            clauses.append(f"{city.zip_code} = '{options.zip_code}'")
        period: Facts = {
            "city": city.label,
            "permit": options.permit,
            "work": options.work,
            "issued_from": start.isoformat(),
            "issued_to": options.issued_to.isoformat() if options.issued_to else None,
        }
        clauses = [clause for clause in clauses if clause]
        table = city.dataset(options.permit)
        links = [f"https://{city.host}/d/{table}"]
        if options.contractor:
            return await self._of_one(city, table, options, clauses, period, links)
        if city.contractor:
            rows, url = await self._ask(
                city.host,
                table,
                city.label,
                select=f"{city.contractor} as name, count(distinct {city.number}) as permits, "
                f"max({city.issued}) as newest",
                where=" and ".join(clauses),
                group=city.contractor,
                order="permits desc, name",
                limit=_MOST_NAMES,
            )
            if len(rows) >= _MOST_NAMES:
                raise UpstreamError(f"{city.label} names too many contractors in this period")
            if any("permits" not in row for row in rows):
                raise UpstreamError(f"The permits of {city.label} have other columns now")
        else:
            rows, url = await self._chicago(city, clauses, options.permit)
        summed = _sums(rows)
        unclear = [one for one in summed if _is_unclear(str(one["contractor"]))]
        companies = [
            {key: value for key, value in company.items() if not key.startswith("new_")}
            for company in summed
            if not _is_person(str(company["contractor"]))
            and company not in unclear
            and (options.min_permits or 1) <= cast(int, company["permits"])
            and (not options.max_permits or cast(int, company["permits"]) <= options.max_permits)
        ]
        companies.sort(key=lambda one: (-cast(int, one["permits"]), str(one["contractor"])))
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
                "permits_of_names_that_can_be_a_person": sum(
                    cast(int, one["permits"]) for one in unclear
                ),
                "note": f"{city.note} Counts are permits in {city.label}, not all work of the "
                "company. A permit shows approval, not that work has started. Companies are joined "
                "when their names differ only in punctuation, legal form or short forms such as "
                "Bros. written_as shows how each name was written. Private people are left out, "
                "and so is a name that can be a person. Search it with contractor.",
            },
            primitives=[_organization(company, period, options.city) for company in page],
            source_urls=[*links, url],
            page=Page(total=len(companies), next_cursor=str(end) if end < len(companies) else None),
            license=f"Open data of {city.label}",
            attribution=city.owner,
        )

    async def _chicago(
        self, city: City, clauses: list[str], trade: str
    ) -> tuple[list[dict[str, JsonValue]], str]:
        """One row for each way a contractor is written, with its permits counted once."""
        permits: dict[str, set[str]] = defaultdict(set)
        newest: dict[str, str] = {}
        nobody: set[str] = set()
        url = ""
        for number in range(_PAGES):
            rows, url = await self._ask(
                city.host,
                city.table,
                city.label,
                select=", ".join([city.number, city.issued, *chicago_columns()]),
                where=" and ".join(clauses),
                order=":id",
                limit=_PAGE_ROWS,
                offset=number * _PAGE_ROWS,
            )
            for row in rows:
                if not (permit := str(row.get(city.number) or "")):
                    raise UpstreamError(f"The permits of {city.label} have other columns now")
                found = chicago_contractors(row)
                for name, trades in found.items():
                    if trade in trades:
                        permits[name].add(permit)
                        newest[name] = max(newest.get(name, ""), str(row.get(city.issued) or ""))
                if not found:
                    nobody.add(permit)
            if len(rows) < _PAGE_ROWS:
                break
        else:
            raise InvalidOptions(
                f"More than {_PAGES * _PAGE_ROWS:,} permits fit. Use a shorter period or set work"
            )
        # A company written in two ways on one permit still has one permit.
        groups: dict[str, list[str]] = defaultdict(list)
        for name in permits:
            groups[_key(name)].append(name)
        seen: dict[str, set[str]] = defaultdict(set)
        counted: list[dict[str, JsonValue]] = []
        for key, names in groups.items():
            for name in sorted(names, key=lambda one: -len(permits[one])):
                own = permits[name] - seen[key]
                seen[key] |= own
                counted.append({"name": name, "permits": len(own), "newest": newest[name]})
        return [*counted, {"permits": len(nobody)}], url

    async def _of_one(
        self,
        city: City,
        table: str,
        options: PermitContractors,
        clauses: list[str],
        period: Facts,
        links: list[str],
    ) -> AdapterResult:
        wanted = WantedName(str(options.contractor))
        column = city.contractor or "||' '||".join(
            f"coalesce({name},'')" for name in chicago_columns() if name.endswith("_name")
        )
        rows, url = await self._ask(
            city.host,
            table,
            city.label,
            select=", ".join(city.columns()),
            where=" and ".join([*clauses, wanted.sql(column)]),
            order=f"{city.issued} desc, {city.number}",
            limit=_MOST_PERMITS,
        )
        if any(city.number not in row for row in rows):
            raise UpstreamError(f"The permits of {city.label} have other columns now")
        named: list[tuple[str, dict[str, JsonValue]]] = []
        for row in rows:
            if city.contractor:
                named.append((str(row.get(city.contractor) or ""), row))
                continue
            held = {
                name: wanted.rank(name)
                for name, trades in chicago_contractors(row).items()
                if options.permit in trades
            }
            near = [(rank, name) for name, rank in held.items() if rank is not None]
            if near:
                named.append((min(near)[1], row))
        return _listed(
            options,
            period,
            [
                _city_permit(city, name, row) | {"name_match": match}
                for name, match, row in _nearest(wanted, named)
            ],
            len(rows) >= _MOST_PERMITS,
            [*links, url],
            city.note,
            f"Open data of {city.label}",
            city.owner,
        )


def _nearest(
    wanted: WantedName, rows: Sequence[tuple[str, Mapping[str, JsonValue]]]
) -> list[tuple[str, str, Mapping[str, JsonValue]]]:
    """Rows of companies with the asked name, the nearest names first and then as they came."""
    fits = [
        (rank, name, row)
        for name, row in rows
        if (rank := wanted.rank(_clean(name))) is not None and not _is_person(name)
    ]
    fits.sort(key=lambda one: one[0])
    return [(name, MATCHES[rank], row) for rank, name, row in fits]


def _listed(
    options: PermitContractors,
    period: Facts,
    permits: list[Facts],
    cut: bool,
    urls: list[str],
    note: str,
    license_text: str,
    attribution: str,
) -> AdapterResult:
    """One page of the permits of a contractor."""
    page = permits[options.offset : options.offset + options.limit]
    end = options.offset + len(page)
    said = (
        f"{CANDIDATE_NOTE} {note} job_value_usd is what the applicant wrote and is often missing "
        "or wrong."
    )
    if cut:
        said += f" Only the newest {_MOST_PERMITS:,} permits with such a name were read."
    found = sorted({str(permit["contractor"]) for permit in page})
    return AdapterResult(
        data={
            **period,
            "permits": cast(JsonValue, page),
            "count": len(page),
            "total": None if cut else len(permits),
            "note": said,
        },
        primitives=[_organization({"contractor": name}, period, options.city) for name in found],
        source_urls=urls,
        page=Page(
            total=None if cut else len(permits),
            next_cursor=str(end) if end < len(permits) else None,
        ),
        license=license_text,
        attribution=attribution,
    )


def _city_permit(city: City, name: str, row: Mapping[str, JsonValue]) -> Facts:
    link = row.get(city.link) if city.link else None
    place = " ".join(str(row[part]) for part in city.address if row.get(part))
    facts: Facts = {
        "permit_number": row[city.number],
        "contractor": _clean(name),
        "issued": str(row.get(city.issued) or "")[:10],
        "status": row.get(city.status),
        "work": row.get(city.kind),
        "description": " ".join(str(row.get(city.description) or "").split())[:300],
        "address": place,
        "zip_code": row.get(city.zip_code),
        "job_value_usd": _whole(row.get(city.value)),
        "record_url": link.get("url") if isinstance(link, dict) else None,
    }
    return {key: value for key, value in facts.items() if value not in (None, "", 0)}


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


def _organization(facts: Facts, period: Facts, city: str = "austin") -> Primitive:
    name = str(facts["contractor"])
    count = facts.get("permits")
    return Organization(
        id=f"{_PROVIDER}:{city}-permits:{_key(name).replace(' ', '-')}",
        provider=_PROVIDER,
        title=name,
        name=name,
        industry="Construction",
        url=f"https://{HOST}/d/{TABLE}"
        if city == "austin"
        else f"https://{CITIES[city].host}/d/{CITIES[city].dataset(str(period['permit']))}",
        summary=f"{count:,} {period['permit']} permits in {period['city']} "
        f"since {period['issued_from']}."
        if isinstance(count, int)
        else None,
        attributes={**period, **facts},
    )
