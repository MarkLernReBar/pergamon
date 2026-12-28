"""New hotels in the building permits of five large cities.

No state lists the hotels that are being built. These cities publish each permit with a
description, so a new hotel shows up there. One hotel needs many permits, for its piles, frame and
shell, so the permits of one address are put together. A permit for a pool or a sign at a hotel is
not a new hotel.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field, JsonValue

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success, note_errors
from pergamon.providers.rental_managers import _kind as _name_kind

City = Literal["austin", "chicago", "los_angeles", "new_york", "seattle"]
_DEFAULT_DAYS = 730
_MOST_PERMITS = 5_000
# Some applicants fill a field with a one, or a cost with 1,000 dollars.
_FEWEST_ROOMS = 5
_LEAST_COST = 100_000


@dataclass(frozen=True, slots=True)
class _Table:
    name: str
    state: str
    host: str
    id: str
    where: str
    date: str
    dated: str
    address: tuple[str, ...]
    description: str
    status: str
    cost: str
    owner: str = ""
    builder: str = ""
    stories: str = ""
    rooms: str = ""


_TABLES: dict[str, _Table] = {
    "austin": _Table(
        "Austin", "TX", "data.austintexas.gov", "3syk-w9eu",
        "permittype='BP' and work_class='New' and (upper(permit_class) like '%HOTEL%' or "
        "upper(description) like '%HOTEL%' or upper(description) like '%MOTEL%')",
        "issue_date", "issued", ("original_address1",), "description", "status_current",
        "total_job_valuation", builder="contractor_company_name", stories="number_of_floors",
        rooms="housing_units",
    ),
    "chicago": _Table(
        "Chicago", "IL", "data.cityofchicago.org", "ydr8-5enu",
        "permit_type like '%NEW CONSTRUCTION%' and (upper(work_description) like '%HOTEL%' or "
        "upper(work_description) like '%MOTEL%')",
        "issue_date", "issued", ("street_number", "street_direction", "street_name"),
        "work_description", "permit_status", "reported_cost", owner="OWNER",
        builder="CONTRACTOR-GENERAL CONTRACTOR",
    ),
    "los_angeles": _Table(
        "Los Angeles", "CA", "data.lacity.org", "pi9x-tg5x",
        "permit_type='Bldg-New' and (use_desc='Hotel' or upper(work_desc) like '%HOTEL%' or "
        "upper(work_desc) like '%MOTEL%')",
        "issue_date", "issued", ("primary_address",), "work_desc", "status_desc", "valuation",
    ),
    "new_york": _Table(
        "New York", "NY", "data.cityofnewyork.us", "w9ak-ipjd",
        "job_type='New Building' and filing_status!='Filing Withdrawn' and "
        "(upper(job_description) like '%HOTEL%' or upper(job_description) like '%MOTEL%')",
        "filing_date", "filed", ("house_no", "street_name", "borough"), "job_description",
        "filing_status", "initial_cost", owner="owner_s_business_name",
        stories="proposed_no_of_stories", rooms="proposed_dwelling_units",
    ),
    "seattle": _Table(
        "Seattle", "WA", "data.seattle.gov", "76t5-zqzr",
        "permittypedesc='New' and (upper(description) like '%HOTEL%' or "
        "upper(description) like '%MOTEL%')",
        "applieddate", "applied for", ("originaladdress1",), "description", "statuscurrent",
        "estprojectcost",
    ),
}  # fmt: skip
HOSTS = tuple(table.host for table in _TABLES.values())

_STORIES = re.compile(r"\b(\d{1,3})[ -]*(?:stor(?:y|ies|ey|eys)|floors?)\b", re.IGNORECASE)
_ROOMS = re.compile(
    r"\b(\d{1,4})[ -]*(?:guest ?|hotel |sleeping )?(?:rooms?|keys?|units?)\b", re.IGNORECASE
)
_HOTEL = re.compile(r"\b(?:hotels?|motels?)\b", re.IGNORECASE)
# Work at a hotel that stands, or beside one, and shelters in a hotel class of the zoning code.
_NOT_A_HOTEL = re.compile(
    r"\b(?:pools?|spa|canop(?:y|ies)|valet|gates?|fence|signs?|tents?|stage|special event"
    r"|erection (?:starts|ends)|cranes?|shelters?|generator|trash|existing (?:\w+ )?hotel"
    r"|tenant buildout|build[- ]?out|for the [\w' ]{3,40} hotel)\b",
    re.IGNORECASE,
)
_WHOLE_HOTEL = re.compile(
    r"\b(?:new|proposed|construct(?:ion)?(?: of)?(?: a| an)?)\b[^.;]{0,90}\b(?:hotel|motel)\b"
    r"|\b\d+[- ]?stor(?:y|ey)[^.;]{0,60}\b(?:hotel|motel)\b",
    re.IGNORECASE,
)


class PlannedHotels(BaseModel, extra="forbid", str_strip_whitespace=True):
    city: City | None = Field(
        default=None, description="One city. Leave it out for all five, one after another."
    )
    since: date | None = Field(
        default=None, description="Only permits from this day on. Default is two years ago."
    )
    limit: int = Field(default=50, ge=1, le=200, description="How many hotels to return.")


def _number(value: Any) -> int | None:
    try:
        number = int(float(str(value)))
    except ValueError:
        return None
    return number if number > 0 else None


def _is_new_hotel(text: str) -> bool:
    return bool(_WHOLE_HOTEL.search(text)) and not _NOT_A_HOTEL.search(text)


def _company(name: Any) -> str | None:
    text = " ".join(str(name or "").split())
    return text if text and _name_kind(text) == "company" else None


def _party(row: dict[str, Any], table: _Table, field: str) -> str | None:
    """Chicago lists the people on a permit as numbered contacts with a role."""
    if table.name != "Chicago" or not field:
        return _company(row.get(field)) if field else None
    for number in range(1, 16):
        if str(row.get(f"contact_{number}_type") or "") == field:
            return _company(row.get(f"contact_{number}_name"))
    return None


def _project(rows: list[dict[str, Any]], table: _Table) -> dict[str, JsonValue] | None:
    """One hotel out of its permits, or nothing when none of them builds a hotel."""
    said = [" ".join(str(row.get(table.description) or "").split()) for row in rows]
    best = [text for text in said if _is_new_hotel(text)]
    if not best:
        return None
    # The longest one describes the whole building, and the short ones a part of it.
    text = max(best, key=len)
    everything = " ".join(best)
    newest = max(rows, key=lambda row: str(row.get(table.date) or ""))
    days = sorted(str(row.get(table.date) or "")[:10] for row in rows)

    def most(field: str, pattern: re.Pattern[str], least: int) -> int | None:
        held = [int(number) for number in pattern.findall(everything)]
        held += [n for row in rows if field and (n := _number(row.get(field)))]
        return max((number for number in held if number >= least), default=None)

    def first(field: str) -> str | None:
        return next((name for row in rows if (name := _party(row, table, field))), None)

    link = newest.get("link")
    return {
        "city": table.name,
        "state": table.state,
        "address": ", ".join(
            filter(None, [" ".join(str(newest.get(name) or "") for name in table.address).strip()])
        ),
        "description": text[:400],
        "stories": most(table.stories, _STORIES, 1),
        "rooms_or_units": most(table.rooms, _ROOMS, _FEWEST_ROOMS),
        "owner": first(table.owner),
        "builder": first(table.builder),
        "permits": len(rows),
        f"first_{table.dated.split()[0]}": days[0],
        f"last_{table.dated.split()[0]}": days[-1],
        "status_of_newest": str(newest.get(table.status) or "") or None,
        "largest_cost_usd": max(
            (n for row in rows if (n := _number(row.get(table.cost))) and n >= _LEAST_COST),
            default=None,
        ),
        "permit_url": link.get("url") if isinstance(link, dict) else None,
        "source_url": f"https://{table.host}/d/{table.id}",
    }


async def planned(
    http: HttpGateway, token: str | None, asked: PlannedHotels, today: date
) -> tuple[list[dict[str, JsonValue]], list[str], list[str]]:
    """The hotels, the tables read and the cities that could not be read."""
    since = asked.since or today - timedelta(days=_DEFAULT_DAYS)
    found: list[dict[str, JsonValue]] = []
    urls: list[str] = []
    failed: list[str] = []
    for key in [asked.city] if asked.city else [*_TABLES]:
        table = _TABLES[key]
        try:
            rows = await _permits(http, token, table, since)
        except UpstreamError as exc:
            if asked.city:
                raise
            note_errors([exc])
            failed.append(table.name)
            continue
        urls.append(f"https://{table.host}/d/{table.id}")
        places: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            address = " ".join(str(row.get(name) or "") for name in table.address)
            places[re.sub(r"\W+", " ", re.sub(r"\b(?:BLDG|UNIT)\b.*", "", address.upper()))].append(
                row
            )
        found += [hotel for group in places.values() if (hotel := _project(group, table))]
    if failed and not urls:
        raise UpstreamError(f"No building permits could be read for {', '.join(failed)}")

    def newest(one: dict[str, JsonValue]) -> str:
        return max(str(value) for name, value in one.items() if name.startswith("last_"))

    return sorted(found, key=newest, reverse=True), urls, failed


async def _permits(
    http: HttpGateway, token: str | None, table: _Table, since: date
) -> list[dict[str, Any]]:
    result = await http.get(
        f"https://{table.host}/resource/{table.id}.json",
        allowed_hosts=(table.host,),
        params={
            "$where": f"{table.date}>='{since.isoformat()}' and {table.where}",
            "$order": f"{table.date} desc",
            "$limit": _MOST_PERMITS,
        },
        headers={"X-App-Token": token} if token else None,
        timeout_seconds=60.0,
    )
    ensure_success(result, provider=f"{table.name} building permits")
    rows = result.json()
    needed = {table.date, table.address[0]}
    held: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else [None]:
        if not isinstance(row, dict) or not needed <= {*row}:
            raise UpstreamError(f"The building permits of {table.name} have changed")
        held.append(row)
    return held
