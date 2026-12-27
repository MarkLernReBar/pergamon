"""More public registers that name who runs rental homes, read into one shape.

Florida licenses every vacation rental and apartment building with its units. Nashville permits
short-term rentals and names a contact. Cleveland registers rentals with an optional manager.
Los Angeles and Chicago list affordable housing with its management company. HUD does the same for
every property in the country that it insures or helps to pay for. Minneapolis and New Orleans name
an employee of the manager, so the domain of the contact email shows the company. Bloomington in
Indiana names an agent. Philadelphia and Denver name the owner only.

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
from typing import Any, NamedTuple, cast

from pydantic import JsonValue

from pergamon.banks import US_STATES
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers import florida_lodging
from pergamon.providers.florida_lodging import LodgingLicense, read_florida_lodging

LOS_ANGELES, CHICAGO = "data.lacity.org", "data.cityofchicago.org"
CLEVELAND, NASHVILLE = "services3.arcgis.com", "services2.arcgis.com"
ESRI, DENVER, PHILADELPHIA = "services.arcgis.com", "services1.arcgis.com", "phl.carto.com"
NEW_ORLEANS, BLOOMINGTON = "data.nola.gov", "data.bloomington.in.gov"
WASHINGTON_DC = "maps2.dcgis.dc.gov"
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
    WASHINGTON_DC,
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
WASHINGTON_DC_LAYER = f"https://{WASHINGTON_DC}/dcgis/rest/services/FEEDS/DCRA/FeatureServer/0"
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
    "shortTermRental"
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
        number = _said(row, "licenseNumber") or _said(row, "rentalID")
        units = _whole(row["licensedUnits"])
        name, phone = Named(_said(row, "ownerName")), ""
        if role != "owner":
            name, phone = _firm(contact, firms)
        facts: Facts = {
            # A person is not repeated here, only the company.
            "listed_as": name.name if name.company or role == "owner" else None,
            "address": _said(row, "address"),
            "city": "Minneapolis",
            "neighborhood": _said(row, "neighborhoodDesc"),
            "units": units,
            "property_type": "Short-term rental" if _said(row, "shortTermRental") == "Yes" else "",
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
    return Holdings(list(held.values()), [url], {"Active_Rental_Licenses": updated})


async def _new_orleans(area: Area, table: Table) -> Holdings:
    columns = (
        "license_number address license_type expiration_date issue_date bedroom_limit "
        "operator_name operator_email operator_phone"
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
    held = []
    for row, contact in zip(rows, contacts, strict=True):
        name, phone = _firm(contact, firms)
        facts: Facts = {
            "listed_as": name.name if name.company else None,
            "address": row["address"],
            "city": "New Orleans",
            "units": 1,
            "bedrooms": _whole(row["bedroom_limit"]),
            "property_type": row["license_type"],
            "registered_on": row["issue_date"][:10],
            "registered_until": row["expiration_date"][:10],
            "registration_id": row["license_number"],
        }
        held.append(
            Holding(
                ref=row["license_number"],
                names=(name,),
                units=1,
                rows=partial(_one_row, facts),
                phone=phone,
                lapsed="" if row["expiration_date"][:10] >= today else "registration_ran_out",
            )
        )
    return Holdings(held)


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
    "cartodb_id address zip licensenum numberofunits legalname initialissuedate expirationdate "
    "ownerismanagingagentinphilly opa_account_num"
).split()
_PHILADELPHIA_ROWS = 15_000
_PHILADELPHIA_WHERE = (
    "licensetype = 'Rental' and licensestatus = 'Active' "
    "and rentalcategory like '%Residential Dwellings%'"
)


async def _philadelphia(area: Area, http: HttpGateway) -> Holdings:
    urls: list[str] = []

    async def ask(query: str) -> list[dict[str, Any]]:
        result = await http.get(
            PHILADELPHIA_SQL,
            allowed_hosts=(PHILADELPHIA,),
            params={"q": query},
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(result, provider="rental-managers")
        body = result.json()
        rows = body.get("rows") if isinstance(body, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise UpstreamError("Philadelphia did not send the expected rows")
        urls.append(result.url)
        return cast(list[dict[str, Any]], rows)

    where = _PHILADELPHIA_WHERE
    if area.zip_code:
        where += f" and zip like '{area.zip_code}%'"
    # People are only counted, so their names and addresses are never asked for.
    others = await ask(
        "select count(*) as licences, sum(numberofunits) as units, count(numberofunits) as counted "
        f"from business_licenses where {where} and legalentitytype is distinct from 'Company'"
    )
    if len(others) != 1 or "licences" not in others[0]:
        raise UpstreamError("Philadelphia did not send the expected count")
    held = [
        Holding(
            ref="private people",
            names=(Named(""),),
            units=_whole(others[0]["units"]),
            rows=lambda: [],
            properties=int(others[0]["licences"]),
            lapsed="private_person",
        )
    ]
    last = 0
    for _ in range(_MOST_PAGES):
        rows = await ask(
            f"select {', '.join(_PHILADELPHIA_COLUMNS)} from business_licenses where {where} "
            f"and legalentitytype = 'Company' and cartodb_id > {last} "
            f"order by cartodb_id limit {_PHILADELPHIA_ROWS}"
        )
        if any(set(_PHILADELPHIA_COLUMNS) - set(row) for row in rows):
            raise UpstreamError("Philadelphia's licences no longer have the expected columns")
        for row in rows:
            units = _whole(row["numberofunits"])
            facts: Facts = {
                "listed_as": _said(row, "legalname"),
                "address": _said(row, "address"),
                "city": "Philadelphia",
                "zip_code": _said(row, "zip")[:5],
                "units": units,
                "owner_is_its_own_agent": {"Yes": True, "No": False}.get(
                    _said(row, "ownerismanagingagentinphilly")
                ),
                "registered_on": _said(row, "initialissuedate")[:10],
                "registered_until": _said(row, "expirationdate")[:10],
                "registration_id": _said(row, "licensenum"),
                "tax_account": _said(row, "opa_account_num"),
            }
            held.append(
                Holding(
                    ref=_said(row, "licensenum"),
                    names=(Named(_said(row, "legalname")),),
                    units=units,
                    rows=partial(_one_row, facts),
                )
            )
        if len(rows) < _PHILADELPHIA_ROWS:
            break
        last = int(rows[-1]["cartodb_id"])
    else:
        raise UpstreamError("Philadelphia's register is larger than this source can read")
    if len(held) == 1 and not area.zip_code:
        raise UpstreamError("Philadelphia sent no company licences where some are always listed")
    return Holdings(held, [PHILADELPHIA_PAGE, *urls[:2]], {})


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
    rows, url, updated = await _layer(http, WASHINGTON_DC_LAYER, where, _DC_FIELDS, "OBJECTID")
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
    if registry == "hud-multifamily":
        return await _hud(area, http)
    if registry == "minneapolis":
        return await _minneapolis(role, area, http)
    if registry == "new-orleans-short-term-rentals":
        return await _new_orleans(area, table)
    if registry == "bloomington-indiana":
        return await _bloomington(role, area, table)
    if registry == "philadelphia":
        return await _philadelphia(area, http)
    if registry == "denver":
        return await _denver(area, http)
    if registry == "washington-dc":
        return await _washington_dc(role, area, http)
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
