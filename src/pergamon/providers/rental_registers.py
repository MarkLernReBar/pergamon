"""More public registers that name who runs rental homes, read into one shape.

Florida licenses every vacation rental and apartment building with its units. Nashville permits
short-term rentals and names a contact. Cleveland registers rentals with an optional manager.
Los Angeles and Chicago list affordable housing with its management company. HUD does the same for
every property in the country that it insures or helps to pay for. Minneapolis and New Orleans name
an employee of the manager, so the domain of the contact email shows the company. Bloomington in
Indiana and Washington DC name an agent. Philadelphia names the owner, who says whether it manages
the home itself. Denver names the owner only.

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

from pydantic import JsonValue

from pergamon.banks import US_STATES
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.prospect_identity import phone as _phone
from pergamon.providers import florida_lodging
from pergamon.providers.bulk_files import Memory
from pergamon.providers.florida_lodging import LodgingLicense, read_florida_lodging

LOS_ANGELES, CHICAGO = "data.lacity.org", "data.cityofchicago.org"
CLEVELAND, NASHVILLE = "services3.arcgis.com", "services2.arcgis.com"
ESRI, DENVER, PHILADELPHIA = "services.arcgis.com", "services1.arcgis.com", "phl.carto.com"
NEW_ORLEANS, BLOOMINGTON = "data.nola.gov", "data.bloomington.in.gov"
WASHINGTON = "maps2.dcgis.dc.gov"
HOSTS = (
    LOS_ANGELES,
    CHICAGO,
    CLEVELAND,
    NASHVILLE,
    ESRI,
    DENVER,
    PHILADELPHIA,
    NEW_ORLEANS,
    BLOOMINGTON,
    WASHINGTON,
    florida_lodging.HOST,
)
NEW_ORLEANS_TABLE, BLOOMINGTON_TABLE = "ufdg-ajws", "9q6j-a8rc"
_HUD = f"https://{ESRI}/VTyQ9soqVukalItT/arcgis/rest/services"
HUD_ASSISTED = f"{_HUD}/MULTIFAMILY_PROPERTIES_ASSISTED/FeatureServer/0"
HUD_INSURED = f"{_HUD}/HUD_Insured_Multifamily_Properties/FeatureServer/0"
MINNEAPOLIS_LAYER = (
    f"https://{ESRI}/afSMGVsC7QlRK1kZ/arcgis/rest/services/Active_Rental_Licenses/FeatureServer/0"
)
DENVER_LAYER = (
    f"https://{DENVER}/zdB7qR0BtYrg0Xpl/arcgis/rest/services/"
    "ODC_residential_rental_property_active_licenses/FeatureServer/52"
)
WASHINGTON_LAYER = f"https://{WASHINGTON}/dcgis/rest/services/FEEDS/DCRA/FeatureServer/0"
PHILADELPHIA_SQL = f"https://{PHILADELPHIA}/api/v2/sql"
PHILADELPHIA_PAGE = (
    "https://opendataphilly.org/datasets/licenses-and-inspections-business-licenses/"
)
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
    """One name in a register. ``person_field`` is for a column mostly of people.

    ``company`` is for a name that is known to be a company, such as the domain of its email.
    """

    name: str
    person_field: bool = False
    company: bool = False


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
    # How many of the properties have a unit count, when only some do.
    counted: int | None = None
    # The published count also covers homes outside the place, so it is not in ``units``.
    shared: bool = False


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


def _one_row(facts: Mapping[str, JsonValue]) -> list[Facts]:
    return [_filled(facts)]


def _whole(text: object) -> int | None:
    """A count, or nothing when it is empty or zero. Anything else is a changed column."""
    plain = str(text if text is not None else "").strip()
    plain = re.sub(r"\.0+$", "", plain)
    if not plain:
        return None
    if not re.fullmatch(r"-?\d+", plain):
        raise UpstreamError("The publisher sent a count that is not a number")
    return int(plain) if int(plain) > 0 else None


def _digits(phone: str) -> str:
    """A ten-digit phone in one style, without its extension. Anything else is not given."""
    digits = _phone(phone) or ""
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
TAX_ROLL = "owner on the city's tax roll"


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
                    shared=partly and units is None and bool(lodging.units),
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
    http: HttpGateway, layer: str, where: str, fields: Sequence[str], key: str, at_once: int = 1
) -> tuple[list[dict[str, Any]], str, str | None]:
    """Every row of one layer, its address and the day it was last changed.

    ``at_once`` pages are asked together, for a server that sends small ones.
    """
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

    async def page(offset: int) -> tuple[list[dict[str, Any]], bool]:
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
                "resultOffset": offset,
            },
        )
        features = body.get("features")
        if not isinstance(features, list) or not all(
            isinstance(row, dict) and isinstance(row.get("attributes"), dict) for row in features
        ):
            raise UpstreamError("The publisher's map service did not send the expected rows")
        found = [row["attributes"] for row in features]
        return found, bool(body.get("exceededTransferLimit")) and bool(found)

    rows, more = await page(0)
    size, asked = len(rows), 1
    while more:
        if asked > _MOST_PAGES:
            raise UpstreamError("The publisher's register is larger than this source can read")
        starts = [len(rows) + size * number for number in range(at_once)]
        asked += at_once
        for found, more in await asyncio.gather(*map(page, starts)):
            rows += found
            if not more:
                break
            if at_once > 1 and len(found) != size:
                raise UpstreamError("The publisher's map service left out rows")
    if not rows:
        raise UpstreamError("The publisher sent an empty register where rows are always listed")
    return rows, layer, _date(stamp)


def _date(stamp: object) -> str | None:
    if not isinstance(stamp, int | float) or not stamp:
        return None
    return datetime.fromtimestamp(stamp / 1000, UTC).date().isoformat()


def _said(row: Mapping[str, Any], column: str) -> str:
    return " ".join(str(row.get(column) or "").split())


def _capitals(name: str) -> str:
    """A name in the form of ``Area.place``."""
    return " ".join(re.findall(r"[^\W_]+", name.upper()))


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
                rows=partial(_one_row, facts),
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
                rows=partial(_one_row, facts),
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
                rows=partial(list, rows),
                properties=len(here),
                counted=sum(1 for number in counts if number) if split else None,
                shared=bool(total) and not split and not whole_project,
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
                rows=partial(_one_row, facts),
                phone=_digits(row["phone_number"]),
            )
        )
    if area.place and not held:
        raise area.missing("a Chicago community area such as Uptown, or a zip_code")
    return Holdings(held)


# ---------------------------------------------------------------- HUD, the whole country

_HUD_FIELDS = (
    "PROPERTY_ID PROPERTY_NAME_TEXT ADDRESS_LINE1_TEXT PLACED_BASE_CITY_NAME_TEXT STD_ST STD_ZIP5 "
    "CNTY_NM2KX TOTAL_UNIT_COUNT TOTAL_ASSISTED_UNIT_COUNT PROPERTY_CATEGORY_NAME "
    "PROPERTY_ON_SITE_PHONE_NUMBER CLIENT_GROUP_NAME MGMT_AGENT_ORG_NAME MGMT_CONTACT_CITY_NAME "
    "MGMT_CONTACT_STATE_CODE MGMT_CONTACT_MAIN_PHN_NBR LOAN_MATURITY_DATE IS_NURSING_HOME_IND "
    "IS_ASSISTED_LIVING_IND IS_BOARD_AND_CARE_IND IS_HOSPITAL_IND"
).split()
_CARE = [name for name in _HUD_FIELDS if name.startswith("IS_")]


def _hud_place(area: Area) -> Callable[[Mapping[str, Any]], bool]:
    """A state, or a city or county with its state. City names repeat across the country."""
    codes = {name.upper(): code for name, code in US_STATES.items()}
    words = area.place.split()
    state, rest = "", ""
    if area.place in codes or area.place in codes.values():
        state = codes.get(area.place, area.place)
    else:
        for cut in range(1, len(words)):
            ending = " ".join(words[cut:])
            if ending in codes or ending in codes.values():
                state, rest = codes.get(ending, ending), " ".join(words[:cut])
                break
    if area.place and not state:
        raise area.missing("a state such as Texas, or a city or county with its state")
    county = rest.removesuffix(" COUNTY")

    def inside(row: Mapping[str, Any]) -> bool:
        def plain(column: str) -> str:
            return " ".join(re.findall(r"[^\W_]+", _said(row, column).upper()))

        return (
            (not state or _said(row, "STD_ST") == state)
            and (not area.zip_code or _said(row, "STD_ZIP5") == area.zip_code)
            and (
                not rest
                or plain("PLACED_BASE_CITY_NAME_TEXT") == rest
                or rest != county
                and plain("CNTY_NM2KX") == county
            )
        )

    return inside


async def _hud(area: Area, http: HttpGateway) -> Holdings:
    inside = _hud_place(area)
    # The two layers share about 5,000 properties under one number.
    found: dict[str, dict[str, Any]] = {}
    updated: dict[str, JsonValue] = {}
    for layer in (HUD_ASSISTED, HUD_INSURED):
        rows, _, day = await _layer(http, layer, "1=1", _HUD_FIELDS, "OBJECTID")
        updated[layer.split("/")[-3]] = day
        for row in rows:
            found.setdefault(_said(row, "PROPERTY_ID"), row)
    held = []
    for number, row in found.items():
        if not inside(row):
            continue
        agent = _said(row, "MGMT_AGENT_ORG_NAME")
        units = _whole(row["TOTAL_UNIT_COUNT"])
        facts: Facts = {
            "listed_as": agent,
            "property_name": _said(row, "PROPERTY_NAME_TEXT"),
            "address": _said(row, "ADDRESS_LINE1_TEXT"),
            "city": _said(row, "PLACED_BASE_CITY_NAME_TEXT"),
            "state": _said(row, "STD_ST"),
            "zip_code": _said(row, "STD_ZIP5"),
            "county": _said(row, "CNTY_NM2KX"),
            "units": units,
            "assisted_units": _whole(row["TOTAL_ASSISTED_UNIT_COUNT"]),
            "property_type": _said(row, "PROPERTY_CATEGORY_NAME"),
            "homes_for": _said(row, "CLIENT_GROUP_NAME"),
            "phone": _digits(_said(row, "PROPERTY_ON_SITE_PHONE_NUMBER")),
            "loan_matures": _date(row["LOAN_MATURITY_DATE"]),
            "registration_id": number,
        }
        held.append(
            Holding(
                ref=number,
                names=(Named("" if agent.upper() == "WRONG TIN" else agent),),
                units=units,
                rows=partial(_one_row, facts),
                office=", ".join(
                    filter(
                        None,
                        (
                            _said(row, "MGMT_CONTACT_CITY_NAME").title(),
                            _said(row, "MGMT_CONTACT_STATE_CODE"),
                        ),
                    )
                ),
                phone=_digits(_said(row, "MGMT_CONTACT_MAIN_PHN_NBR")),
                lapsed="care_home_or_hospital"
                if any(_said(row, flag) == "Y" for flag in _CARE)
                else "",
            )
        )
    if area.place and not held:
        raise area.missing("a state, or a city or county with its state, such as Dallas TX")
    return Holdings(held, [HUD_ASSISTED, HUD_INSURED], updated)


# ---------------------------------------------------------------- companies by email domain

# Local internet providers whose customers run one or two homes.
_LOCAL_MAIL = frozenset(
    "usfamily.net usinternet.com usiwireless.com visi.com mninter.net eatel.net duck.com".split()
)


def _mail_domain(email: str) -> str:
    """The company domain of an email, or nothing for webmail."""
    # The hotel sources import the rental managers, so this cannot stand at the top.
    from pergamon.providers.hotel_operators import _read_domain

    kind, domain = _read_domain(email.rpartition("@")[2])
    return "" if kind in ("none", "webmail") or domain in _LOCAL_MAIL else domain


class _Contact(NamedTuple):
    name: str
    email: str
    phone: str
    units: int | None


class _Firm(NamedTuple):
    name: str
    phones: frozenset[str]


# A landlord with one home often writes from work. Below both numbers a domain is mostly an
# employer such as a bank or a school, not a manager.
_FIRM_LICENCES, _FIRM_UNITS = 3, 10


def _firms(contacts: Iterable[_Contact]) -> dict[str, _Firm]:
    """The companies behind the email domains of a register.

    The register mostly names an employee. Where it names the company behind the domain, that name
    is used. Otherwise the domain is. A phone number is kept when two contacts share it, because
    any other can be the own phone of an employee.
    """
    found: dict[str, list[_Contact]] = defaultdict(list)
    for contact in contacts:
        if domain := _mail_domain(contact.email):
            found[domain].append(contact)
    firms = {}
    for domain, group in found.items():
        if len(group) < _FIRM_LICENCES and sum(one.units or 0 for one in group) < _FIRM_UNITS:
            continue
        label = domain.split(".")[0].replace("-", "")
        names: Counter[str] = Counter()
        callers: dict[str, set[str]] = defaultdict(set)
        for contact in group:
            name = " ".join(re.sub(r"\(.*?\)|\(.*", " ", contact.name).split())
            if re.sub(r"[^a-z0-9]", "", name.casefold()) == label:
                names[name] += 1
            callers[_digits(contact.phone)].add(contact.name.casefold())
        firms[domain] = _Firm(
            max(names, key=lambda name: (names[name], name)) if names else domain,
            frozenset(phone for phone, people in callers.items() if phone and len(people) > 1),
        )
    return firms


def _firm(contact: _Contact, firms: Mapping[str, _Firm]) -> tuple[Named, str]:
    """Who the contact works for and a phone number of that company."""
    firm = firms.get(_mail_domain(contact.email))
    if not firm:
        return Named(contact.name, person_field=True), ""
    phone = _digits(contact.phone)
    return Named(firm.name, company=True), phone if phone in firm.phones else ""


_MINNEAPOLIS_FIELDS = (
    "rentalID licenseNumber tier status issueDate expirationDate address ownerName applicantName "
    "applicantCity applicantState applicantPhone applicantEmail licensedUnits neighborhoodDesc "
    "communityDesc shortTermRental"
).split()


async def _minneapolis(role: str, area: Area, http: HttpGateway) -> Holdings:
    rows, url, updated = await _layer(
        http, MINNEAPOLIS_LAYER, "1=1", _MINNEAPOLIS_FIELDS, "OBJECTID"
    )
    contacts = [
        _Contact(
            _said(row, "applicantName"),
            _said(row, "applicantEmail"),
            _said(row, "applicantPhone"),
            _whole(row["licensedUnits"]),
        )
        for row in rows
    ]
    firms = _firms(contacts)
    held: dict[str, Holding] = {}
    for row, contact in zip(rows, contacts, strict=True):
        parts = (_said(row, "neighborhoodDesc"), _said(row, "communityDesc"))
        if area.place and area.place not in map(_capitals, parts):
            continue
        number = _said(row, "licenseNumber") or _said(row, "rentalID")
        units = _whole(row["licensedUnits"])
        manager, phone = _firm(contact, firms)
        name = manager
        if role == "owner":
            name, phone = Named(_said(row, "ownerName")), ""
        facts: Facts = {
            # A person is not repeated here, only the company.
            "listed_as": name.name if name.company or role == "owner" else None,
            "owner": _said(row, "ownerName") if role != "owner" else None,
            "managed_by": manager.name if role == "owner" and manager.company else None,
            "address": _said(row, "address"),
            "city": "Minneapolis",
            "neighborhood": parts[0],
            "community": parts[1],
            "units": units,
            "property_type": "Short-term rental" if _said(row, "shortTermRental") == "Yes" else "",
            "tier": _said(row, "tier"),
            "registered_on": _said(row, "issueDate")[:10],
            "registered_until": _said(row, "expirationDate")[:10],
            "registration_id": number,
        }
        held[number] = Holding(
            ref=number,
            names=(name,),
            units=units,
            rows=partial(_one_row, facts),
            office=", ".join(
                filter(None, (_said(row, "applicantCity").title(), _said(row, "applicantState")))
            )
            if name.company
            else "",
            phone=phone,
            lapsed="" if _said(row, "status") == "Active" else "not_active",
        )
    if area.place and not held:
        raise area.missing(
            "a Minneapolis neighborhood such as Uptown or a community such as Northeast"
        )
    return Holdings(list(held.values()), [url], {"Active_Rental_Licenses": updated})


async def _new_orleans(role: str, table: Table) -> Holdings:
    columns = (
        "license_number address license_type expiration_date issue_date bedroom_limit "
        "operator_name operator_email operator_phone license_holder_name link"
    ).split()
    # The city also lists the licences of the operators themselves, which name no home.
    rows = [
        row
        for row in await table(NEW_ORLEANS, NEW_ORLEANS_TABLE, columns)
        if row["license_type"]
        in ("Short Term Rental Commercial Owner", "Non-Commercial Short Term Rental")
    ]
    if not rows:
        raise UpstreamError("New Orleans sent no licences of short-term rentals")
    contacts = [
        _Contact(row["operator_name"], row["operator_email"], row["operator_phone"], 1)
        for row in rows
    ]
    firms = _firms(contacts)
    today = datetime.now(UTC).date().isoformat()
    held: dict[str, Holding] = {}
    # A licence that is being renewed stands twice under one number. The later term is kept.
    for row, contact in sorted(
        zip(rows, contacts, strict=True), key=lambda pair: pair[0]["expiration_date"]
    ):
        manager, phone = _firm(contact, firms)
        name, holder = manager, " ".join(row["license_holder_name"].split())
        if role == "owner":
            name, phone = Named(holder), ""
        link = re.search(r"https://onestopapp\.nola\.gov/[^\s)]+", row["link"])
        facts: Facts = {
            "listed_as": name.name if name.company or role == "owner" else None,
            "owner": holder if role != "owner" else None,
            "managed_by": manager.name if role == "owner" and manager.company else None,
            "address": row["address"],
            "city": "New Orleans",
            "units": 1,
            "bedrooms": _whole(row["bedroom_limit"]),
            "property_type": row["license_type"],
            "registered_on": row["issue_date"][:10],
            "registered_until": row["expiration_date"][:10],
            "registration_id": row["license_number"],
            "record_url": link[0] if link else None,
        }
        held[row["license_number"]] = Holding(
            ref=row["license_number"],
            names=(name,),
            units=1,
            rows=partial(_one_row, facts),
            phone=phone,
            lapsed="" if row["expiration_date"][:10] >= today else "registration_ran_out",
        )
    return Holdings(list(held.values()))


# ---------------------------------------------------------------- names in a column of their own


_COMPANY_WORD = re.compile(
    r"(?i)\b(?:llc|inc|corp|lp|ltd|company|co|group|partners|services|management|properties|"
    r"rentals|realty|realtors|apartments|estate|housing|homes|living|investments|bloomington)\b"
)


def _without_contact(name: str) -> str:
    """The company alone, where the register writes a contact person behind it."""
    from pergamon.providers.rental_managers import _given_names  # it imports this module

    words = name.split()
    for cut in (len(words) - 3, len(words) - 2):
        if cut < 1:
            continue
        company, person = " ".join(words[:cut]), " ".join(words[cut:])
        given = re.sub(r"\W", "", words[cut]).upper() in _given_names()
        if given and _COMPANY_WORD.search(company) and not _COMPANY_WORD.search(person):
            return company.rstrip(" ,-/")
    return name


async def _bloomington(role: str, area: Area, table: Table) -> Holdings:
    columns = (
        "permit_num property_address property_type status expiredate contact_type contact_name "
        "contact_city contact_state buildings units"
    ).split()
    today = datetime.now(UTC).date().isoformat()
    permits: dict[str, list[Row]] = defaultdict(list)
    for row in await table(BLOOMINGTON, BLOOMINGTON_TABLE, columns):
        if row["status"] in ("Issued", "Temporary"):
            permits[row["permit_num"]].append(row)
    if not permits:
        raise UpstreamError("Bloomington sent no rental permits that are issued")
    kind = "Owner" if role == "owner" else "Agent"
    held = []
    for permit, contacts in permits.items():
        row = contacts[0]
        named = [contact for contact in contacts if contact["contact_type"] == kind]
        names = [_without_contact(contact["contact_name"]) for contact in named]
        units = _whole(row["units"])
        facts: Facts = {
            "listed_as": ", ".join(names),
            "address": row["property_address"],
            "city": "Bloomington",
            "units": units,
            "buildings": _whole(row["buildings"]),
            "property_type": row["property_type"],
            "registered_until": row["expiredate"][:10],
            "registration_id": permit,
        }
        held.append(
            Holding(
                ref=permit,
                names=tuple(Named(name) for name in names) or (Named(""),),
                units=units,
                rows=partial(_one_row, facts),
                office=", ".join(
                    filter(None, (named[0]["contact_city"].title(), named[0]["contact_state"]))
                )
                if named
                else "",
                lapsed="" if row["expiredate"][:10] >= today else "registration_ran_out",
            )
        )
    return Holdings(held)


_PHILADELPHIA_COLUMNS = (
    "address zip licensenum numberofunits legalname business_name opa_owner initialissuedate "
    "expirationdate ownerismanagingagentinphilly opa_account_num"
).split()
_PHILADELPHIA_COUNTS = ["zip", "licences", "units"]
_PHILADELPHIA_WHERE = (
    "licensetype = 'Rental' and licensestatus = 'Active' "
    "and rentalcategory like '%Residential Dwellings%'"
)
_PHILADELPHIA_PEOPLE = f"{_PHILADELPHIA_WHERE} and legalentitytype is distinct from 'Company'"
# A few owners write their agent behind their own name, as in ELM OWNER LLC (AGT: ACME REALTY).
_AGENT_MARK = r"\((c/o|agt|agent|mgr)\M"
_AGENT = re.compile(r"(?i)\((?:(?:c/o|agt|agent|mgr)\b[\s:.,]*)+([^()]*)")


class _Rented(NamedTuple):
    """One licence in Philadelphia. ``holder`` is empty for a private person."""

    address: str
    zip_code: str
    number: str
    units: int | None
    holder: str
    trading: str
    agent: str
    tax_owner: str
    since: str
    until: str
    own_agent: bool | None
    account: str


class _Philadelphia(NamedTuple):
    companies: list[_Rented]
    # The licences of private people that name an agent, and the number of all by ZIP code.
    agents: list[_Rented]
    people: list[tuple[str, int, int]]
    url: str


def _philadelphia_table(content: bytes, columns: Sequence[str]) -> list[Row]:
    rows = csv.reader(io.StringIO(content.decode("utf-8-sig", "replace"), newline=""))
    if next(rows, None) != list(columns):
        raise UpstreamError("Philadelphia did not send the expected rental licences")
    found = [*rows]
    if any(len(row) != len(columns) for row in found):
        raise UpstreamError("Philadelphia did not send its rental licences to the end")
    return [dict(zip(columns, row, strict=True)) for row in found]


def _philadelphia_licence(row: Row) -> _Rented:
    trading, agent = _said(row, "business_name"), _AGENT.search(row["business_name"])
    holder = intern(_said(row, "legalname"))
    return _Rented(
        address=_said(row, "address"),
        zip_code=intern(row["zip"][:5]),
        number=row["licensenum"],
        units=_whole(row["numberofunits"]),
        holder=holder,
        trading="" if "(" in trading or trading == holder else trading,
        agent=intern(" ".join(agent[1].split())) if agent else "",
        tax_owner=intern(_said(row, "opa_owner")),
        since=row["initialissuedate"][:10],
        until=row["expirationdate"][:10],
        own_agent={"Yes": True, "No": False}.get(row["ownerismanagingagentinphilly"]),
        account=row["opa_account_num"],
    )


async def _read_philadelphia(http: HttpGateway) -> _Philadelphia:
    async def ask(query: str, columns: Sequence[str]) -> tuple[list[Row], str]:
        result = await http.get(
            PHILADELPHIA_SQL,
            allowed_hosts=(PHILADELPHIA,),
            params={"format": "csv", "q": query},
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(result, provider="rental-managers")
        rows = await asyncio.to_thread(_philadelphia_table, result.content, columns)
        return rows, result.url

    names = ", ".join(_PHILADELPHIA_COLUMNS)
    companies, url = await ask(
        f"select {names} from business_licenses where {_PHILADELPHIA_WHERE} "
        "and legalentitytype = 'Company' order by cartodb_id",
        _PHILADELPHIA_COLUMNS,
    )
    if not companies:
        raise UpstreamError("Philadelphia sent no company licences where some are always listed")
    # The names of private people are never asked for, only the agent that one of them wrote down.
    hidden = {
        "legalname": "'' as legalname",
        "opa_owner": "'' as opa_owner",
        "business_name": ("substr(business_name, position('(' in business_name)) as business_name"),
    }
    chosen = ", ".join(hidden.get(name, name) for name in _PHILADELPHIA_COLUMNS)
    agents, _ = await ask(
        f"select {chosen} from business_licenses where {_PHILADELPHIA_PEOPLE} "
        f"and business_name ~* '^[^(]*{_AGENT_MARK}' order by cartodb_id",
        _PHILADELPHIA_COLUMNS,
    )
    people, _ = await ask(
        "select substr(zip, 1, 5) as zip, count(*) as licences, sum(numberofunits) as units "
        f"from business_licenses where {_PHILADELPHIA_PEOPLE} group by 1 order by 1",
        _PHILADELPHIA_COUNTS,
    )
    return _Philadelphia(
        [_philadelphia_licence(row) for row in companies],
        [_philadelphia_licence(row) for row in agents],
        [(r["zip"], _whole(r["licences"]) or 0, _whole(r["units"]) or 0) for r in people],
        url,
    )


async def _philadelphia(role: str, area: Area, http: HttpGateway, memory: Memory) -> Holdings:
    read = await memory.remember("philadelphia", lambda: _read_philadelphia(http))
    owner = role == "owner"

    def here(zip_code: str) -> bool:
        return not area.zip_code or zip_code == area.zip_code

    agents = [] if owner else [one for one in read.agents if here(one.zip_code)]
    people = [(count, units) for zip_code, count, units in read.people if here(zip_code)]
    held = [
        Holding(
            ref="private people",
            names=(Named(""),),
            units=sum(units for _, units in people) - sum(one.units or 0 for one in agents),
            rows=lambda: [],
            properties=sum(count for count, _ in people) - len(agents),
            lapsed="private_person",
        )
    ]
    for one in (*(one for one in read.companies if here(one.zip_code)), *agents):
        name = one.holder if owner or not one.agent and one.own_agent else one.agent
        facts: Facts = {
            "listed_as": name,
            "owner": one.holder if name != one.holder else None,
            "trading_name": one.trading,
            "owner_on_tax_roll": one.tax_owner,
            "agent": one.agent if owner else None,
            "address": one.address,
            "city": "Philadelphia",
            "zip_code": one.zip_code,
            "units": one.units,
            "owner_is_its_own_agent": one.own_agent,
            "registered_on": one.since,
            "registered_until": one.until,
            "registration_id": one.number,
            "tax_account": one.account,
        }
        others = (Other(one.trading, TRADING), Other(one.tax_owner, TAX_ROLL))
        held.append(
            Holding(
                ref=one.number,
                names=(Named(name),),
                units=one.units,
                rows=partial(_one_row, facts),
                others=tuple(other for other in others if other.name) if owner else (),
                lapsed="" if name else "agent_not_published",
            )
        )
    return Holdings(held, [PHILADELPHIA_PAGE, read.url], {})


# ---------------------------------------------------------------- Washington DC

_WASHINGTON_FIELDS = (
    "CUSTOMERNUMBER BUSINESSACTIVITY ENTITYNAME ENTITYTRADENAME ENTITYTYPE AGENTENTITY "
    "PREMISEADDRESS WARD INITIALISSUEDATE LICENSEENDDATE DATAREFRESHEDON"
).split()
_WASHINGTON_WHERE = (
    "LICENSESTATUS = 'Active' AND (BUSINESSACTIVITY = 'Apartment' OR "
    "BUSINESSACTIVITY LIKE '%Rental%') AND BUSINESSACTIVITY <> 'Auto Rental'"
)
# Companies that only take in letters or file the forms for an owner.
_FILING_SERVICE = re.compile(
    r"(?i)\b(?:registered|resident|statutory|authori[sz]ed) (?:dc |d\.c\. )?agents?"
    r"|\bagents? (?:services?|group|solutions?)|\bagents,? inc|\bc\.? ?t\.? corp"
    r"|corpora\w*ion (?:system|service|trust)|\bcsc\b|cogency|rent ?jiffy|\bbbl\b"
    r"|corporate (?:creations|business systems|services?)|business filings|incorp services"
    r"|incorporat(?:ing|ion)|capitol (?:corporate )?services|legalzoom|legalinc|paracorp|vcorp"
    r"|\blegal\b|\blaw\b|attorneys?|accounting|\bcpas?\b|\btax\b"
)


class _Licensed(NamedTuple):
    """One licence in Washington DC."""

    number: str
    kind: str
    holder: str
    trading: str
    private: bool
    agent: str
    address: str
    zip_code: str
    ward: str
    since: str | None
    until: str | None


def _washington_licence(row: Mapping[str, Any]) -> _Licensed:
    street, *rest = [part.strip() for part in _said(row, "PREMISEADDRESS").split(",")]
    ward = _said(row, "WARD")
    # A second name behind a semicolon is a contact person.
    agent = re.sub(r"(?i)^c/o\b\s*", "", _said(row, "AGENTENTITY").partition(";")[0])
    trading = _said(row, "ENTITYTRADENAME")
    return _Licensed(
        number=_said(row, "CUSTOMERNUMBER"),
        kind=intern(_said(row, "BUSINESSACTIVITY")),
        holder=intern(
            re.sub(r"(?i)^c/o\b\s*", "", _said(row, "ENTITYNAME").partition(";")[0]).strip()
        ),
        trading="" if trading.upper() in ("N/A", "NA", "NONE") else trading,
        private=_said(row, "ENTITYTYPE") == "Sole Proprietorship",
        agent=intern(agent.strip()),
        address=street,
        zip_code=next((intern(part) for part in rest if re.fullmatch(r"\d{5}", part)), ""),
        ward=intern(f"Ward {ward}" if ward.isdigit() else ward),
        since=_date(row.get("INITIALISSUEDATE")),
        until=_date(row.get("LICENSEENDDATE")),
    )


def _washington_manager(one: _Licensed) -> str:
    """The company that runs the home for its owner, as far as the licence shows it.

    The licence of a private owner carries the company in whose care it is. Other licences name an
    agent, who is mostly the property manager and else a filing service.
    """
    from pergamon.providers.rental_managers import _kind  # it imports this module

    holder = one.holder or one.trading
    number = one.address.partition(" ")[0]
    # Some owners write the address of the home as its company name.
    named_like_home = bool(number) and number in re.findall(r"\w+", holder)
    if (
        one.private
        and not named_like_home
        and not _FILING_SERVICE.search(holder)
        and _kind(holder) == "company"
    ):
        return holder
    return "" if _FILING_SERVICE.search(one.agent) else one.agent


async def _washington(role: str, area: Area, http: HttpGateway, memory: Memory) -> Holdings:
    async def build() -> tuple[list[_Licensed], str | None]:
        rows, _, _ = await _layer(
            http, WASHINGTON_LAYER, _WASHINGTON_WHERE, _WASHINGTON_FIELDS, "OBJECTID", at_once=4
        )
        return [_washington_licence(row) for row in rows], _date(rows[0]["DATAREFRESHEDON"])

    licences, updated = await memory.remember("washington-dc", build)
    held = []
    for one in licences:
        if area.zip_code and one.zip_code != area.zip_code:
            continue
        if area.place and one.ward.upper() != area.place:
            continue
        name = (one.holder or one.trading) if role == "owner" else _washington_manager(one)
        facts: Facts = {
            "listed_as": name,
            "owner": one.holder if role != "owner" and not one.private else None,
            "trading_name": one.trading if one.trading != name else None,
            "registered_agent": one.agent,
            "address": one.address,
            "city": "Washington",
            "zip_code": one.zip_code,
            "ward": one.ward,
            "property_type": one.kind,
            "registered_on": one.since,
            "registered_until": one.until,
            "registration_id": one.number,
        }
        trades = role == "owner" and one.trading and one.trading != name
        held.append(
            Holding(
                ref=one.number,
                names=(Named(name),),
                units=None,
                rows=partial(_one_row, facts),
                others=(Other(one.trading, TRADING),) if trades else (),
                lapsed="private_person" if role == "owner" and one.private else "",
            )
        )
    if area.place and not held:
        raise area.missing("a ward such as Ward 2, or a zip_code")
    return Holdings(held, [WASHINGTON_LAYER], {"DCRA_Basic_Business_Licenses": updated})


_DENVER_FIELDS = "LICENSE_NUM LICENSE_STATUS ENTITY_NAME ADDRESS ZIP EXPIRATION_DATE".split()


async def _denver(area: Area, http: HttpGateway) -> Holdings:
    rows, url, updated = await _layer(http, DENVER_LAYER, "1=1", _DENVER_FIELDS, "OBJECTID")
    held: dict[str, Holding] = {}
    for row in rows:
        if area.zip_code and _said(row, "ZIP")[:5] != area.zip_code:
            continue
        number, address = _said(row, "LICENSE_NUM"), _said(row, "ADDRESS")
        facts: Facts = {
            "listed_as": _said(row, "ENTITY_NAME"),
            "address": address,
            "city": "Denver",
            "zip_code": _said(row, "ZIP")[:5],
            "registered_until": _said(row, "EXPIRATION_DATE").split(" ")[0],
            "registration_id": number,
        }
        # One licence covers several addresses of a complex.
        held[f"{number}/{address}"] = Holding(
            ref=f"{number}/{address}",
            names=(Named(_said(row, "ENTITY_NAME")),),
            units=None,
            rows=partial(_one_row, facts),
            lapsed="" if _said(row, "LICENSE_STATUS").endswith("Active") else "not_active",
        )
    return Holdings(list(held.values()), [url], {"Residential_Rental_Property": updated})


async def read_holdings(
    registry: str, role: str, area: Area, http: HttpGateway, table: Table, memory: Memory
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
    if registry == "hud-multifamily":
        return await _hud(area, http)
    if registry == "minneapolis":
        return await _minneapolis(role, area, http)
    if registry == "new-orleans-short-term-rentals":
        return await _new_orleans(role, table)
    if registry == "bloomington-indiana":
        return await _bloomington(role, area, table)
    if registry == "philadelphia":
        return await _philadelphia(role, area, http, memory)
    if registry == "washington-dc":
        return await _washington(role, area, http, memory)
    if registry == "denver":
        return await _denver(area, http)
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
