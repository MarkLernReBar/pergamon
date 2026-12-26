"""Six more public registers that name who runs rental homes, read into one shape.

Florida licenses every vacation rental and apartment building with its units. Nashville permits
short-term rentals and names a contact. Cleveland registers rentals with an optional manager.
Los Angeles and Chicago list affordable housing with its management company.

``rental_managers`` sorts the names into companies and people and adds the counts up.
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Any, NamedTuple

from pydantic import JsonValue

from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers import florida_lodging
from pergamon.providers.florida_lodging import LodgingLicense, read_florida_lodging

LOS_ANGELES, CHICAGO = "data.lacity.org", "data.cityofchicago.org"
CLEVELAND, NASHVILLE = "services3.arcgis.com", "services2.arcgis.com"
HOSTS = (LOS_ANGELES, CHICAGO, CLEVELAND, NASHVILLE, florida_lodging.HOST)
LA_TABLE, CHICAGO_TABLE = "mymu-zi3s", "s6ha-ppgi"
CLEVELAND_LAYER = f"https://{CLEVELAND}/dty2kHktVXHrqO8i/arcgis/rest/services/Rental_Registrations/FeatureServer/0"
NASHVILLE_LAYER = (
    f"https://{NASHVILLE}/HdTo6HJqh92wn4D8/arcgis/rest/services/"
    "Residential_Short_Term_Rental_Permits_view/FeatureServer/0"
)
_PAGE = 5_000
_MOST_PAGES = 40
_TIMEOUT_SECONDS = 60.0

Row = dict[str, str]
Facts = dict[str, JsonValue]
# The Socrata reader of the adapter: host, table, columns.
Table = Callable[[str, str, Sequence[str]], Awaitable[list[Row]]]


class Named(NamedTuple):
    """One name in a register. ``person_field`` is for a column mostly of people."""

    name: str
    person_field: bool = False


class Other(NamedTuple):
    """Another name for the same company, and what the register calls it."""

    name: str
    means: str


@dataclass(slots=True)
class Holding:
    """One registration, licence or project. ``units`` is empty when no count fits the place."""

    ref: str
    names: tuple[Named, ...]
    units: int | None
    rows: Callable[[], list[Facts]]
    properties: int = 1
    others: tuple[Other, ...] = ()
    kind: str = ""
    office: str = ""
    phone: str = ""
    lapsed: str = ""


@dataclass(slots=True)
class Holdings:
    held: list[Holding]
    urls: list[str] = field(default_factory=list)
    updated: dict[str, JsonValue] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Area:
    """``place`` is in capitals, or empty for the whole register."""

    place: str
    zip_code: str | None
    asked: str | None

    def missing(self, what: str) -> InvalidOptions:
        return InvalidOptions(f"No property in this register is in {self.asked}. Use {what}.")


def _filled(facts: Mapping[str, JsonValue]) -> Facts:
    return {name: value for name, value in facts.items() if value not in (None, "", [])}


def _whole(text: object) -> int | None:
    """A count, or nothing when it is empty or zero. Anything else is a changed column."""
    plain = str(text if text is not None else "").strip().removesuffix(".0")
    if not plain:
        return None
    if not re.fullmatch(r"-?\d+", plain):
        raise UpstreamError("The publisher sent a count that is not a number")
    return int(plain) if int(plain) > 0 else None


def _digits(phone: str) -> str:
    """A ten-digit phone in one style. Anything else is not given."""
    digits = re.sub(r"\D", "", phone)[-10:]
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}" if len(digits) == 10 else ""


# ---------------------------------------------------------------- Florida


# A mailing name is often a desk or a flat, not a company.
_NO_COMPANY = re.compile(
    r"(?i)\b(?:accounting|accounts? payable|billing|department|dept|division|licen[cs]\w+|office"
    r"|permits?|tax)\b|\b(?:unit|apt|#) ?\d"
)
TRADING = "trading name on the licence"
MAILING = "name on the mailing address"
BUILDING = "property name on the licence"


def _florida_names(lodging: LodgingLicense) -> tuple[tuple[Named, ...], tuple[Other, ...]]:
    # A manager with many homes holds one licence for each list of homes.
    holder = re.sub(r"(?i)[\s,-]+list\s*#?\s*\d+$", "", lodging.holder)
    building = lodging.rank in florida_lodging.APARTMENTS
    others = (
        Other(lodging.trading_name, BUILDING if building else TRADING),
        Other(re.sub(r"(?i)^(?:c/o|attn)\b[:\s]*", "", lodging.mail_name), MAILING),
    )
    return (Named(holder),), tuple(
        other for other in others if other.name and not _NO_COMPANY.search(other.name)
    )


def _florida_rows(lodging: LodgingLicense, places: Sequence[int]) -> list[Facts]:
    homes = lodging.homes
    one = len(homes) == 1
    return [
        _filled(
            {
                "listed_as": lodging.holder,
                "property_name": lodging.trading_name,
                "address": " ".join(part for part in (home.street, home.unit) if part),
                "city": home.city.title(),
                "zip_code": home.zip[:5],
                "county": home.county,
                "units": lodging.units if one else None,
                "units_on_licence": None if one else lodging.units,
                "licence_kind": " ".join(
                    part for part in (lodging.kind, florida_lodging.RANKS[lodging.rank]) if part
                ),
                "registered_until": lodging.expires,
                "registration_id": lodging.number,
            }
        )
        for home in (homes[number] for number in places)
    ]


async def _florida(ranks: frozenset[str], area: Area, http: HttpGateway) -> Holdings:
    register = await read_florida_lodging(http)
    name = area.place.removesuffix(" COUNTY")
    # The state still writes Dade for Miami-Dade County.
    name = "DADE" if name == "MIAMI DADE" else name

    def build() -> list[Holding]:
        licenses = [row for row in register.licenses if row.rank in ranks]
        if not licenses:
            raise UpstreamError("Florida sent no licences of this kind")
        held = []
        for lodging in licenses:
            inside = list(range(len(lodging.places)))
            if name or area.zip_code:
                inside = [
                    number
                    for number, home in enumerate(lodging.homes)
                    if (
                        not name
                        or home.county.upper().replace("-", " ") == name
                        or home.city.upper() == name
                    )
                    and (not area.zip_code or home.zip.startswith(area.zip_code))
                ]
                if not inside:
                    continue
            partly = len(inside) < len(lodging.places)
            units = lodging.units
            if partly:
                # Each row of a collective licence is one home. Other licences cannot be split.
                collective = lodging.kind == "collective"
                units = min(len(inside), units or 0) or None if collective else None
            names, others = _florida_names(lodging)
            held.append(
                Holding(
                    ref=lodging.number,
                    names=names,
                    units=units,
                    rows=partial(_florida_rows, lodging, inside),
                    properties=len(inside),
                    others=others,
                    kind=lodging.kind,
                    office=", ".join(
                        part for part in (lodging.mail_city.title(), lodging.mail_state) if part
                    ),
                    phone=_digits(lodging.phone),
                    lapsed="" if lodging.current else "registration_ran_out",
                )
            )
        return held

    held = await asyncio.to_thread(build)
    if name and not held:
        raise area.missing("a city or county in Florida")
    return Holdings(
        held, [florida_lodging.PAGE, *florida_lodging.URLS], {"hrlodge1-7.csv": register.updated}
    )


# ---------------------------------------------------------------- ArcGIS layers


async def _layer(
    http: HttpGateway, layer: str, where: str, fields: Sequence[str], key: str
) -> tuple[list[dict[str, Any]], str, str | None]:
    """Every row of one layer, its address and the day it was last changed."""
    host = layer.split("/")[2]

    async def get(url: str, params: dict[str, str | int]) -> dict[str, Any]:
        result = await http.get(
            url, allowed_hosts=(host,), params=params, timeout_seconds=_TIMEOUT_SECONDS
        )
        ensure_success(result, provider="rental-managers")
        body = result.json()
        # ArcGIS reports a failure with status 200.
        if not isinstance(body, dict) or "error" in body:
            raise UpstreamError("The publisher's map service refused the query")
        return body

    about = await get(layer, {"f": "json"})
    stamp = (about.get("editingInfo") or {}).get("dataLastEditDate")
    columns = {entry.get("name") for entry in about.get("fields") or []}
    if missing := set(fields) - columns:
        raise UpstreamError(f"The publisher's register no longer has {', '.join(sorted(missing))}")
    rows: list[dict[str, Any]] = []
    for _ in range(_MOST_PAGES):
        body = await get(
            f"{layer}/query",
            {
                "f": "json",
                "where": where,
                "outFields": ",".join([key, *fields]),
                "returnGeometry": "false",
                "orderByFields": key,
                "resultRecordCount": _PAGE,
                "maxRecordCountFactor": 5,
                "resultOffset": len(rows),
            },
        )
        features = body.get("features")
        if not isinstance(features, list) or not all(
            isinstance(row, dict) and isinstance(row.get("attributes"), dict) for row in features
        ):
            raise UpstreamError("The publisher's map service did not send the expected rows")
        rows += [row["attributes"] for row in features]
        if not body.get("exceededTransferLimit") or not features:
            break
    else:
        raise UpstreamError("The publisher's register is larger than this source can read")
    if not rows:
        raise UpstreamError("The publisher sent an empty register where rows are always listed")
    return rows, layer, _date(stamp)


def _date(stamp: object) -> str | None:
    if not isinstance(stamp, int | float) or not stamp:
        return None
    return datetime.fromtimestamp(stamp / 1000, UTC).date().isoformat()


def _said(row: Mapping[str, Any], column: str) -> str:
    return " ".join(str(row.get(column) or "").split())


def _once(name: str) -> str:
    """EXAMPLE LLC EXAMPLE LLC is one name typed as a first and a last name."""
    words = name.split()
    half = len(words) // 2
    return " ".join(words[:half]) if half and words[:half] == words[half:] else name


_CLEVELAND_FIELDS = (
    "Record_ID File_Date Address_Full Units Owner_Name Owner_Org_Name "
    "Local_Agent_In_Charge_Org_Name "
    "Property_Management_Name Property_Management_Org_Name Property_Management_Phone "
    "ACCELA_CITIZEN_ACCESS_URL DW_Neighborhood"
).split()


async def _cleveland(role: str, area: Area, http: HttpGateway) -> Holdings:
    rows, url, updated = await _layer(
        http,
        CLEVELAND_LAYER,
        "Active_Registration_Current_Year = 'Yes'",
        _CLEVELAND_FIELDS,
        "OBJECTID",
    )
    newest: dict[str, dict[str, Any]] = {}
    for row in rows:
        # A home that was registered again keeps its older record.
        address = _said(row, "Address_Full").upper()
        if area.zip_code and not re.search(rf"\b{area.zip_code}\b", address[-12:]):
            continue
        known = newest.get(address)
        if known is None or (row["File_Date"] or 0) >= (known["File_Date"] or 0):
            newest[address] = row
    held = []
    for address, row in newest.items():
        if role == "owner":
            org, person = _said(row, "Owner_Org_Name"), _said(row, "Owner_Name")
        else:
            org = _said(row, "Property_Management_Org_Name")
            person = _said(row, "Property_Management_Name")
            org = org or ("" if person else _said(row, "Local_Agent_In_Charge_Org_Name"))
        name = Named(org) if org else Named(_once(person), person_field=True)
        units = _whole(row["Units"])
        # The city writes the street, the city, the state and the ZIP code with commas.
        street, *rest = [part.strip() for part in _said(row, "Address_Full").split(",")]
        facts: Facts = {
            "listed_as": name.name,
            "address": street,
            "city": "Cleveland",
            "zip_code": rest[-1][:5] if rest and rest[-1][:5].isdigit() else None,
            "neighborhood": _said(row, "DW_Neighborhood"),
            "units": units,
            "registered_on": _date(row["File_Date"]),
            "registration_id": _said(row, "Record_ID"),
            "record_url": _said(row, "ACCELA_CITIZEN_ACCESS_URL"),
        }
        held.append(
            Holding(
                ref=_said(row, "Record_ID") or address,
                names=(name,),
                units=units,
                rows=lambda facts=facts: [_filled(facts)],  # type: ignore[misc]
                phone=_digits(_said(row, "Property_Management_Phone")) if role != "owner" else "",
            )
        )
    return Holdings(held, [url], {"Rental_Registrations": updated})


_NASHVILLE_FIELDS = (
    "Permit__ Permit_Subtype_Description Date_Issued Address ZIP Expiration_Date "
    "Permit_Owner_Name Contact"
).split()


async def _nashville(role: str, area: Area, http: HttpGateway) -> Holdings:
    rows, url, updated = await _layer(
        http, NASHVILLE_LAYER, "Permit_Status = 'ISSUED'", _NASHVILLE_FIELDS, "ObjectId"
    )
    today = datetime.now(UTC).timestamp() * 1000
    newest: dict[str, dict[str, Any]] = {}
    for row in rows:
        if area.zip_code and not _said(row, "ZIP").startswith(area.zip_code):
            continue
        # Several homes of one building can share an address, so only a permit counts once.
        permit = _said(row, "Permit__")
        known = newest.get(permit)
        if known is None or (row["Expiration_Date"] or 0) >= (known["Expiration_Date"] or 0):
            newest[permit] = row
    held = []
    for permit, row in newest.items():
        name = _said(row, "Permit_Owner_Name" if role == "owner" else "Contact")
        facts: Facts = {
            "listed_as": name,
            "address": _said(row, "Address"),
            "city": "Nashville",
            "zip_code": _said(row, "ZIP")[:5],
            "units": 1,
            "property_type": _said(row, "Permit_Subtype_Description"),
            "registered_on": _date(row["Date_Issued"]),
            "registered_until": _date(row["Expiration_Date"]),
            "registration_id": permit,
        }
        held.append(
            Holding(
                ref=permit,
                names=(Named(name),),
                units=1,
                rows=lambda facts=facts: [_filled(facts)],  # type: ignore[misc]
                lapsed="registration_ran_out" if (row["Expiration_Date"] or 0) < today else "",
            )
        )
    return Holdings(held, [url], {"Residential_Short_Term_Rental_Permits": updated})


# ---------------------------------------------------------------- affordable housing of two cities


async def _los_angeles(area: Area, table: Table) -> Holdings:
    columns = (
        "project_number name development_stage address site_cd site_units project_total_units "
        "housing_type in_service_date management_company contact_phone date_stamp"
    ).split()
    projects: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for row in await table(LOS_ANGELES, LA_TABLE, columns):
        projects[row["project_number"], row["management_company"]].append(row)
    held = []
    for (project, company), sites in projects.items():
        here = [r for r in sites if not area.zip_code or r["address"].endswith(area.zip_code)]
        if not here:
            continue
        counts = [_whole(row["site_units"]) for row in here]
        # Many projects with several sites give only the total of the project.
        total = _whole(here[0]["project_total_units"])
        split = any(counts)
        whole_project = not split and len(here) == len(sites)
        rows: list[Facts] = []
        for row, units in zip(here, counts, strict=True):
            street, _, place = row["address"].partition("  ")
            street = re.sub(r",? CA \d{5}$", "", street)
            rows.append(
                _filled(
                    {
                        "listed_as": company,
                        "property_name": row["name"],
                        "address": street,
                        "city": place.split(",")[0],
                        "zip_code": row["address"][-5:] if row["address"][-5:].isdigit() else None,
                        "units": units or (total if whole_project else None),
                        "units_are_for": f"All {len(sites)} sites of the project together"
                        if whole_project and len(sites) > 1
                        else None,
                        "property_type": row["housing_type"].capitalize(),
                        "in_service": row["in_service_date"][:10],
                        "registration_id": project,
                    }
                )
            )
        held.append(
            Holding(
                ref=f"{project}/{company}",
                names=(Named("" if company == "N/A" else company),),
                units=sum(filter(None, counts)) if split else total if whole_project else None,
                rows=lambda rows=rows: rows,  # type: ignore[misc]
                properties=len(here),
                phone=_digits(here[0]["contact_phone"]),
                lapsed="" if here[0]["development_stage"] == "In-Service" else "not_finished",
            )
        )
    return Holdings(held)


async def _chicago(area: Area, table: Table) -> Holdings:
    columns = (
        "property_name address zip_code community_area property_type phone_number "
        "management_company units"
    ).split()
    held = []
    for number, row in enumerate(await table(CHICAGO, CHICAGO_TABLE, columns)):
        if area.zip_code and row["zip_code"][:5] != area.zip_code:
            continue
        if area.place and row["community_area"].upper() != area.place:
            continue
        units = _whole(row["units"])
        facts: Facts = {
            "listed_as": row["management_company"],
            "property_name": row["property_name"],
            "address": row["address"],
            "city": "Chicago",
            "zip_code": row["zip_code"],
            "neighborhood": row["community_area"],
            "units": units,
            "property_type": row["property_type"],
        }
        held.append(
            Holding(
                ref=f"{row['address']}/{number}",
                names=(Named(row["management_company"]),),
                units=units,
                rows=lambda facts=facts: [_filled(facts)],  # type: ignore[misc]
                phone=_digits(row["phone_number"]),
            )
        )
    if area.place and not held:
        raise area.missing("a Chicago community area such as Uptown, or a zip_code")
    return Holdings(held)


async def read_holdings(
    registry: str, role: str, area: Area, http: HttpGateway, table: Table
) -> Holdings:
    if registry == "florida-vacation-rentals":
        return await _florida(florida_lodging.VACATION_RENTALS, area, http)
    if registry == "florida-apartments":
        return await _florida(florida_lodging.APARTMENTS, area, http)
    if registry == "cleveland":
        return await _cleveland(role, area, http)
    if registry == "nashville-short-term-rentals":
        return await _nashville(role, area, http)
    if registry == "los-angeles-affordable":
        return await _los_angeles(area, table)
    if registry == "chicago-affordable":
        return await _chicago(area, table)
    raise KeyError(registry)


def most_common(
    values: Iterable[str], limit: int = 3, key: Callable[[str], str] = str.upper
) -> list[JsonValue]:
    """The most frequent values. Spellings with the same key count as one."""
    counted: Counter[str] = Counter()
    shown: dict[str, str] = {}
    for value in sorted(value for value in values if value):
        counted[key(value)] += 1
        shown.setdefault(key(value), value)
    return [shown[value] for value, _ in counted.most_common(limit)]
