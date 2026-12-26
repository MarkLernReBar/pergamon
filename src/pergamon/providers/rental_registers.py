"""Six more public registers that name who runs rental homes, read into one shape.

Florida licenses every vacation rental and apartment building with its units. Nashville permits
short-term rentals and names a contact. Cleveland registers rentals with an optional manager.
Los Angeles and Chicago list affordable housing with its management company.

``rental_managers`` sorts the names into companies and people and adds the counts up.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from sys import intern
from typing import Any, NamedTuple
from weakref import WeakKeyDictionary

from pydantic import JsonValue

from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers import florida_lodging
from pergamon.providers.bulk_files import Memory, free_memory
from pergamon.providers.florida_lodging import LodgingLicense, read_florida_lodging

LOS_ANGELES, CHICAGO = "data.lacity.org", "data.cityofchicago.org"
CLEVELAND, NASHVILLE = "services3.arcgis.com", "services2.arcgis.com"
PHILADELPHIA = "phl.carto.com"
MINNEAPOLIS = "services.arcgis.com"
WASHINGTON_DC = "maps2.dcgis.dc.gov"
NEW_ORLEANS = "data.nola.gov"
HOSTS = (
    LOS_ANGELES,
    CHICAGO,
    CLEVELAND,
    NASHVILLE,
    PHILADELPHIA,
    MINNEAPOLIS,
    WASHINGTON_DC,
    NEW_ORLEANS,
    florida_lodging.HOST,
)
LA_TABLE, CHICAGO_TABLE, NOLA_TABLE = "mymu-zi3s", "s6ha-ppgi", "en36-xvxg"
CLEVELAND_LAYER = f"https://{CLEVELAND}/dty2kHktVXHrqO8i/arcgis/rest/services/Rental_Registrations/FeatureServer/0"
NASHVILLE_LAYER = (
    f"https://{NASHVILLE}/HdTo6HJqh92wn4D8/arcgis/rest/services/"
    "Residential_Short_Term_Rental_Permits_view/FeatureServer/0"
)
MINNEAPOLIS_LAYER = (
    f"https://{MINNEAPOLIS}/afSMGVsC7QlRK1kZ/arcgis/rest/services/"
    "Active_Rental_Licenses/FeatureServer/0"
)
WASHINGTON_DC_LAYER = f"https://{WASHINGTON_DC}/dcgis/rest/services/FEEDS/DCRA/FeatureServer/0"
PHILADELPHIA_SQL = f"https://{PHILADELPHIA}/api/v2/sql"
PHILADELPHIA_PAGE = "https://opendataphilly.org/datasets/licenses-and-inspections-business-licenses/"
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
    if isinstance(stamp, str):
        text = stamp.strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}", text):
            return text[:10]
        return None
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


# --------------------------------------------------------- Philadelphia, Minneapolis, DC, NOLA

_PHL_COLUMNS = (
    "licensenum",
    "legalname",
    "business_name",
    "opa_owner",
    "address",
    "zip",
    "numberofunits",
    "initialissuedate",
    "expirationdate",
)
_PHL_CACHE: WeakKeyDictionary[HttpGateway, Memory] = WeakKeyDictionary()
_PHL_TTL_SECONDS = 6 * 3_600.0


class _PhlRecord(NamedTuple):
    lic_num: str
    legal: str
    biz: str
    owner: str
    address: str
    zip5: str
    units: int | None
    issued: str | None
    expires: str | None


def _parse_phl_csv(raw_bytes: bytes) -> tuple[_PhlRecord, ...]:
    stream = io.TextIOWrapper(io.BytesIO(raw_bytes), encoding="utf-8-sig", newline="")
    reader = csv.reader(stream)
    header = next(reader, None)
    if not header or tuple(header) != _PHL_COLUMNS:
        raise UpstreamError("Philadelphia Carto did not send the expected rental license table")
    parsed: list[_PhlRecord] = []
    for row in reader:
        if len(row) != len(_PHL_COLUMNS):
            continue
        lic_num, legal, biz, owner, address, zip_raw, units_raw, issued, expires = row
        zip5 = intern(zip_raw[:5]) if zip_raw else ""
        units = _whole(units_raw.split(".")[0] if "." in units_raw else units_raw)
        parsed.append(
            _PhlRecord(
                lic_num=lic_num.strip(),
                legal=intern(legal.strip()) if legal.strip() else "",
                biz=intern(biz.strip()) if biz.strip() else "",
                owner=intern(owner.strip()) if owner.strip() else "",
                address=address.strip(),
                zip5=zip5,
                units=units,
                issued=_date(issued),
                expires=_date(expires),
            )
        )
    if not parsed:
        raise UpstreamError("Philadelphia Carto returned an empty rental license table")
    free_memory()
    return tuple(parsed)


def _phl_group_rows(recs: tuple[_PhlRecord, ...], primary: str) -> list[Facts]:
    return [
        _filled(
            {
                "listed_as": primary,
                "address": rec.address,
                "city": "Philadelphia",
                "zip_code": rec.zip5 or None,
                "units": rec.units,
                "registered_on": rec.issued,
                "registered_until": rec.expires,
                "registration_id": rec.lic_num,
            }
        )
        for rec in recs
    ]


async def _philadelphia(role: str, area: Area, http: HttpGateway) -> Holdings:
    memory = _PHL_CACHE.setdefault(http, Memory(ttl_seconds=_PHL_TTL_SECONDS))
    query = (
        "SELECT licensenum, legalname, business_name, opa_owner, address, zip, numberofunits, "
        "initialissuedate, expirationdate FROM business_licenses "
        "WHERE licensetype = 'Rental' AND licensestatus = 'Active'"
    )

    async def load() -> tuple[tuple[_PhlRecord, ...], str]:
        result = await http.get(
            PHILADELPHIA_SQL,
            allowed_hosts=(PHILADELPHIA,),
            params={"format": "csv", "q": query},
            timeout_seconds=90.0,
        )
        ensure_success(result, provider="rental-managers")
        parsed = await asyncio.to_thread(_parse_phl_csv, result.content)
        return parsed, result.url

    rows, url = await asyncio.shield(memory.remember("phl-rentals", load))

    def build() -> list[Holding]:
        grouped: dict[tuple[str, str, bool], list[_PhlRecord]] = defaultdict(list)
        for rec in rows:
            if area.zip_code and rec.zip5 != area.zip_code:
                continue
            if role == "owner":
                primary, biz = rec.owner or rec.legal or rec.biz, ""
            else:
                primary = rec.legal or rec.biz
                biz = rec.biz if rec.biz and rec.biz != primary else ""
            grouped[(primary, biz, rec.units is not None)].append(rec)
        held: list[Holding] = []
        for idx, ((primary, biz, has_units), recs) in enumerate(grouped.items()):
            others: tuple[Other, ...] = (Other(biz, TRADING),) if biz else ()
            units = sum(rec.units or 0 for rec in recs) if has_units else None
            held.append(
                Holding(
                    ref=f"phl:{idx}",
                    names=(Named(primary),),
                    units=units,
                    properties=len(recs),
                    rows=partial(_phl_group_rows, tuple(recs), primary),
                    others=others,
                )
            )
        free_memory()
        return held

    held = await asyncio.to_thread(build)
    return Holdings(held, [url], {"business_licenses": None})


_MINNEAPOLIS_FIELDS = (
    "licenseNumber address licensedUnits ownerName applicantName applicantPhone "
    "neighborhoodDesc communityDesc tier shortTermRental issueDate expirationDate"
).split()


def _mpls_rows(row: Mapping[str, Any], primary: str, units: int | None) -> list[Facts]:
    neighborhood = _said(row, "neighborhoodDesc")
    community = _said(row, "communityDesc")
    return [
        _filled(
            {
                "listed_as": primary,
                "address": _said(row, "address"),
                "city": "Minneapolis",
                "neighborhood": neighborhood or community,
                "units": units,
                "property_type": (
                    "Short-term rental"
                    if _said(row, "shortTermRental").upper() == "YES"
                    else _said(row, "tier")
                ),
                "registered_on": _date(row.get("issueDate")),
                "registered_until": _date(row.get("expirationDate")),
                "registration_id": _said(row, "licenseNumber"),
            }
        )
    ]


async def _minneapolis(role: str, area: Area, http: HttpGateway) -> Holdings:
    rows, url, updated = await _layer(
        http, MINNEAPOLIS_LAYER, "1=1", _MINNEAPOLIS_FIELDS, "OBJECTID"
    )
    held: list[Holding] = []
    for idx, row in enumerate(rows):
        neighborhood = _said(row, "neighborhoodDesc")
        community = _said(row, "communityDesc")
        if area.place and area.place not in (neighborhood.upper(), community.upper()):
            continue
        units = _whole(row.get("licensedUnits"))
        owner = _said(row, "ownerName")
        applicant = _said(row, "applicantName")
        name = Named(owner) if role == "owner" else Named(applicant or owner)
        others = (
            (Other(owner, "owner on the licence"),)
            if role == "manager" and applicant and owner and owner != applicant
            else ()
        )
        lic_num = _said(row, "licenseNumber")
        held.append(
            Holding(
                ref=lic_num or f"mpls-{idx}",
                names=(name,),
                units=units,
                rows=partial(_mpls_rows, row, name.name, units),
                others=others,
                phone=_digits(_said(row, "applicantPhone")) if role != "owner" else "",
            )
        )
    if area.place and not held:
        raise area.missing("a Minneapolis neighborhood or community such as Northeast or Uptown")
    return Holdings(held, [url], {"Active_Rental_Licenses": updated})


_DC_FIELDS = (
    "CUSTOMERNUMBER BUSINESSACTIVITY ENTITYNAME ENTITYTRADENAME AGENTENTITY "
    "PREMISEADDRESS WARD INITIALISSUEDATE LICENSEENDDATE"
).split()


def _dc_rows(row: Mapping[str, Any], primary: str, zip5: str) -> list[Facts]:
    addr = _said(row, "PREMISEADDRESS")
    street = addr.split(",")[0].strip() if addr else ""
    return [
        _filled(
            {
                "listed_as": primary,
                "address": street,
                "city": "Washington",
                "zip_code": zip5 or None,
                "neighborhood": _said(row, "WARD"),
                "property_type": _said(row, "BUSINESSACTIVITY"),
                "registered_agent": _said(row, "AGENTENTITY") or None,
                "registered_on": _date(row.get("INITIALISSUEDATE")),
                "registered_until": _date(row.get("LICENSEENDDATE")),
                "registration_id": _said(row, "CUSTOMERNUMBER"),
            }
        )
    ]


async def _washington_dc(role: str, area: Area, http: HttpGateway) -> Holdings:
    where = (
        "LICENSESTATUS='Active' AND "
        "(BUSINESSACTIVITY LIKE '%Rental%' OR BUSINESSACTIVITY='Apartment')"
    )
    rows, url, updated = await _layer(
        http, WASHINGTON_DC_LAYER, where, _DC_FIELDS, "OBJECTID"
    )
    held: list[Holding] = []
    for idx, row in enumerate(rows):
        ward = _said(row, "WARD")
        addr = _said(row, "PREMISEADDRESS")
        zip_match = re.search(r"\b(20\d{3})\b", addr)
        zip5 = zip_match.group(1) if zip_match else ""
        if area.zip_code and zip5 != area.zip_code:
            continue
        if area.place and ward.upper() != area.place:
            continue
        entity = _said(row, "ENTITYNAME")
        trade = _said(row, "ENTITYTRADENAME")
        if role == "owner":
            primary = entity or trade
            others: tuple[Other, ...] = (
                (Other(trade, TRADING),) if trade and trade != primary else ()
            )
        else:
            primary = trade or entity
            others = (Other(entity, "licensed entity"),) if entity and entity != primary else ()
        cust_num = _said(row, "CUSTOMERNUMBER")
        held.append(
            Holding(
                ref=cust_num or f"dc-{idx}",
                names=(Named(primary),),
                units=None,
                rows=partial(_dc_rows, row, primary, zip5),
                others=others,
            )
        )
    if area.place and not held:
        raise area.missing("a DC ward such as Ward 2, or a zip_code")
    return Holdings(held, [url], {"DCRA_Basic_Business_Licenses": updated})


def _nola_rows(row: Row, primary: str, lic: str) -> list[Facts]:
    return [
        _filled(
            {
                "listed_as": primary,
                "address": row["address"].strip(),
                "city": "New Orleans",
                "units": 1,
                "property_type": row["license_type"].strip(),
                "registered_on": _date(row["issue_date"]),
                "registered_until": _date(row["expiration_date"]),
                "registration_id": lic,
                "record_url": row["link"].strip() or None,
            }
        )
    ]


async def _new_orleans(role: str, area: Area, table: Table) -> Holdings:
    columns = (
        "license_number address license_type current_status expired expiration_date issue_date "
        "contact_name contact_phone license_holder_name operator_permit_number bedroom_limit link"
    ).split()
    held: list[Holding] = []
    for idx, row in enumerate(await table(NEW_ORLEANS, NOLA_TABLE, columns)):
        active = row["current_status"].upper() == "ISSUED" and row["expired"].upper() == "NO"
        holder = row["license_holder_name"].strip()
        contact = row["contact_name"].strip()
        name = (
            Named(holder)
            if role == "owner"
            else Named(contact or holder, person_field=bool(contact))
        )
        others = (
            (Other(holder, "licence holder"),)
            if role == "manager" and contact and holder and holder != contact
            else ()
        )
        lic = row["license_number"].strip() or f"nola-{idx}"
        held.append(
            Holding(
                ref=lic,
                names=(name,),
                units=1,
                rows=partial(_nola_rows, row, name.name, lic),
                others=others,
                phone=_digits(row["contact_phone"]) if role != "owner" else "",
                lapsed="" if active else "registration_ran_out",
            )
        )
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
    if registry == "philadelphia":
        return await _philadelphia(role, area, http)
    if registry == "minneapolis":
        return await _minneapolis(role, area, http)
    if registry == "washington-dc":
        return await _washington_dc(role, area, http)
    if registry == "new-orleans-short-term-rentals":
        return await _new_orleans(role, area, table)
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
