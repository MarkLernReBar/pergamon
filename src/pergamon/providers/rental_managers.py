"""Which companies manage rental homes, from public registers that name the manager.

Oregon lists affordable housing with its management company. New York City lists the managing agent
of every registered building. Seattle lists the property contact of every registered rental. The
other registers are read in ``rental_registers``. Each count covers one register only, so it is a
floor and never the size of a company.

The New York contacts hold no unit counts and the portal joins no tables without a key. So the
publisher adds up the units of each registration, and the two answers are matched here.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import time
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from functools import lru_cache
from importlib import resources
from typing import Literal, NamedTuple, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success, note_held
from pergamon.primitives import Organization, Place, Primitive
from pergamon.providers import florida_lodging, rental_licences, rental_registers
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.cms_owners import _words
from pergamon.providers.rental_licences import Licence, LicenceSearch
from pergamon.providers.rental_registers import (
    BUILDING,
    TAX_ROLL,
    Area,
    Holding,
    Row,
    most_common,
    read_holdings,
)

OREGON, NEW_YORK, SEATTLE = "data.oregon.gov", "data.cityofnewyork.us", "cos-data.seattle.gov"
HOSTS = tuple(
    dict.fromkeys((OREGON, NEW_YORK, SEATTLE, *rental_registers.HOSTS, *rental_licences.HOSTS))
)
_HOUSING = "p9yn-ftai"
_REGISTRATIONS, _CONTACTS, _BUILDINGS = "tesw-yqqr", "feu5-w2e2", "kj4p-ruqc"
_RENTALS = "j2xh-c7vt"
_MOST_ROWS = 500_000
_TIMEOUT_SECONDS = 60.0
_KEPT_SECONDS = 6 * 3_600
_KEPT_TABLES = 6
_MOST_CANDIDATES = 25

RegisterId = Literal[
    "oregon",
    "new-york-city",
    "seattle",
    "florida-vacation-rentals",
    "florida-apartments",
    "nashville-short-term-rentals",
    "cleveland",
    "los-angeles-affordable",
    "chicago-affordable",
    "hud-multifamily",
    "minneapolis",
    "new-orleans-short-term-rentals",
    "bloomington-indiana",
    "philadelphia",
    "washington-dc",
    "denver",
]
Role = Literal["manager", "owner"]
Facts = dict[str, JsonValue]


class _Register(NamedTuple):
    name: str
    publisher: str
    page: str
    covers: str
    roles: dict[str, str]
    license: str
    # Which homes the units of a property are, where a reader could take them for others.
    units_mean: str = ""


REGISTERS: dict[str, _Register] = {
    "oregon": _Register(
        "Oregon Affordable Housing Inventory",
        "Oregon Housing and Community Services",
        f"https://{OREGON}/d/{_HOUSING}",
        "Affordable rental housing with income or rent limits in Oregon. Market-rate buildings are "
        "not in it. Only finished properties count. The state warns that some unit counts of "
        "projects with several sites may be wrong. A project total that is repeated at each site "
        "counts once. A few properties are listed under two names and then count twice.",
        {
            "manager": "Named as the property management company.",
            "owner": "Named as the owner of the property.",
        },
        "Oregon open data. The table states no licence and no guarantee against errors.",
    ),
    "new-york-city": _Register(
        "New York City housing registrations",
        "NYC Department of Housing Preservation and Development",
        f"https://{NEW_YORK}/d/{_REGISTRATIONS}",
        "Buildings with three or more homes, and one or two family homes that the owner does not "
        "live in. Only registrations that are still valid count. Public housing is left out, as "
        "its registrations do not name a manager per building. units are apartments. rooms are "
        "rooms without their own bath or kitchen and are not part of units.",
        {
            "manager": "Named as the managing agent. Co-ops and condos are included, so a home may "
            "be lived in by its owner.",
            "owner": "Named as the corporate owner. This is often a company set up for one "
            "building, so one landlord can be spread over many names.",
        },
        "NYC Open Data Terms of Use. https://opendata.cityofnewyork.us/overview/#termsofuse",
        "units are apartments. rooms are single rooms and are not part of units.",
    ),
    "seattle": _Register(
        "Seattle Rental Property Registration",
        "Seattle Department of Construction and Inspections",
        f"https://{SEATTLE}/d/{_RENTALS}",
        "Rental homes registered with the City of Seattle. A few buildings are registered twice "
        "and then count twice.",
        {
            "manager": "Named as the property contact. The city calls it the contact name for the "
            "property management, so it can also be the owner or the building itself. Set "
            "min_properties to 2 to skip most single buildings."
        },
        "Public domain.",
    ),
    "florida-vacation-rentals": _Register(
        "Florida vacation rental licences",
        florida_lodging.PUBLISHER,
        florida_lodging.PAGE,
        "Every licensed vacation rental in Florida, both condominiums and houses. Only current "
        "licences count. A licence counts its units once, and properties are the addresses on it. "
        "A collective licence covers homes at different addresses that an agent runs, so its units "
        "are the best sign of homes managed for others. A group licence covers units in one "
        "building or complex. A resort or an owners' association also holds one. Homes outside "
        "Florida are missing.",
        {
            "manager": "Named as the licence holder. This is the rental manager on a collective "
            "licence. On other licences it can be the owner or the resort itself."
        },
        florida_lodging.LICENSE,
    ),
    "florida-apartments": _Register(
        "Florida apartment building licences",
        florida_lodging.PUBLISHER,
        florida_lodging.PAGE,
        "Licensed apartment buildings in Florida with five or more units. Only current licences "
        "count. Condominiums that owners rent out one by one are not in it.",
        {
            "manager": "Named as the licence holder. This is often a company set up for one "
            "building and sometimes the management company, so a manager can be missing. A name "
            "is also matched against the trading name and the mailing address."
        },
        florida_lodging.LICENSE,
    ),
    "nashville-short-term-rentals": _Register(
        "Nashville residential short-term rental permits",
        "Metropolitan Government of Nashville and Davidson County",
        rental_registers.NASHVILLE_LAYER,
        "Permits that are issued and have not run out. One permit is one home, so units are "
        "permits. Hotels and homes outside the county are missing.",
        {
            "manager": "Named as the contact on the permit. It can be the manager, one of its "
            "employees or the owner. Permits with the name of an employee are left out as people, "
            "so a manager can run many more.",
            "owner": "Named as the owner of the permit.",
        },
        "Nashville open data. The layer states no licence.",
    ),
    "cleveland": _Register(
        "Cleveland rental registrations",
        "City of Cleveland",
        rental_registers.CLEVELAND_LAYER,
        "Rental homes that the City of Cleveland marks as registered this year. One address counts "
        "once. Few registrations name a manager, so most managed homes are missing for role "
        "manager.",
        {
            "manager": "Named as the property management company, or as the local agent in charge "
            "when no manager is named.",
            "owner": "Named as the owner. This is often a company set up for a few homes.",
        },
        "City of Cleveland open data. The layer states no licence.",
    ),
    "los-angeles-affordable": _Register(
        "Los Angeles affordable housing projects",
        "Los Angeles Housing Department",
        f"https://{rental_registers.LOS_ANGELES}/d/{rental_registers.LA_TABLE}",
        "Affordable housing that the City of Los Angeles helped to pay for since 2003. Only "
        "projects in service count. Market-rate buildings are not in it.",
        {"manager": "Named as the management company."},
        "City of Los Angeles open data. The table states no licence.",
    ),
    "chicago-affordable": _Register(
        "Chicago affordable rental housing developments",
        "City of Chicago",
        f"https://{rental_registers.CHICAGO}/d/{rental_registers.CHICAGO_TABLE}",
        "Rental housing that the City of Chicago supports. Market-rate buildings are not in it. "
        "The city updates the list rarely, so check publisher_updated.",
        {"manager": "Named as the management company."},
        "City of Chicago open data. https://www.chicago.gov/city/en/narr/foia/data_disclaimer.html",
    ),
    "hud-multifamily": _Register(
        "HUD multifamily properties",
        "U.S. Department of Housing and Urban Development",
        rental_registers.HUD_ASSISTED,
        "Every property in the United States with rent help from HUD or a mortgage that HUD "
        "insures, about 36,000 with market-rate buildings among them. Other apartments are "
        "missing. Nursing homes, assisted living and hospitals are left out. units are all homes "
        "of a property, with or without help.",
        {"manager": "Named as the management agent of the property."},
        "U.S. Government public data.",
        "units are all homes of a property, with or without rent help. assisted_units is the part "
        "that has it.",
    ),
    "minneapolis": _Register(
        "Minneapolis rental licences",
        "City of Minneapolis",
        rental_registers.MINNEAPOLIS_LAYER,
        "Every rental licence that is active in Minneapolis, with its licensed units and its tier, "
        "by which the city sets how often it inspects.",
        {
            "manager": "The register names the person who answers for the property. The company is "
            "read from the domain of that person's email, so a manager is often shown as a "
            "domain. Contacts with a private email are left out as people, and so are domains "
            "with fewer than 3 licences and 10 units, which are mostly an employer. A large owner "
            "that runs its own homes is listed too. Agents of one estate agency share its domain.",
            "owner": "Named as the owner. This is often a company set up for one building.",
        },
        "City of Minneapolis open data. The layer states no licence.",
    ),
    "new-orleans-short-term-rentals": _Register(
        "New Orleans short-term rental licences",
        "City of New Orleans",
        f"https://{rental_registers.NEW_ORLEANS}/d/{rental_registers.NEW_ORLEANS_TABLE}",
        "Short-term rentals with a licence that has not run out. One licence is one home.",
        {
            "manager": "The register names the licensed operator, who is a person. The company is "
            "read from the domain of that person's email, so a manager is often shown as a "
            "domain. Operators with a private email are left out as people, and so are domains "
            "with fewer than 3 licences.",
            "owner": "Named as the holder of the licence.",
        },
        "City of New Orleans open data. The table states no licence.",
    ),
    "bloomington-indiana": _Register(
        "Bloomington rental permits",
        "City of Bloomington, Indiana",
        f"https://{rental_registers.BLOOMINGTON}/d/{rental_registers.BLOOMINGTON_TABLE}",
        "Rental homes in Bloomington, Indiana with a permit that has not run out.",
        {
            "manager": "Named as the agent on the permit. Half of the permits name no agent.",
            "owner": "Named as the owner on the permit.",
        },
        "City of Bloomington open data. The table states no licence.",
    ),
    "philadelphia": _Register(
        "Philadelphia rental licences",
        "City of Philadelphia, Department of Licenses and Inspections",
        rental_registers.PHILADELPHIA_PAGE,
        "Active rental licences for homes in Philadelphia. Hotels, dormitories and care homes are "
        "left out. owner_is_its_own_agent says whether the owner is its own managing agent. "
        "owner_on_tax_roll is the owner in the tax records, which can be older.",
        {
            "manager": "The licence names the owner and not the manager. So this is the agent that "
            "a few owners wrote behind their own name, or else the owner where it told the city "
            "that it is its own managing agent. The other owners have an agent whom the city does "
            "not publish, so most managers for others are missing.",
            "owner": "The company that holds the licence, mostly the owner. This is often a "
            "company set up for one building, so one landlord can be spread over many names.",
        },
        "City of Philadelphia open data. https://www.phila.gov/terms-of-use/",
    ),
    "washington-dc": _Register(
        "Washington DC rental licences",
        "District of Columbia Department of Licensing and Consumer Protection",
        rental_registers.WASHINGTON_LAYER,
        "Active licences for apartment buildings, rented houses and short-term rentals in "
        "Washington, DC. The city publishes no units here, so sort and filter by properties. One "
        "licence is one property.",
        {
            "manager": "The licence names no manager as such. Shown is the company in whose care "
            "the licence of a private owner is, or else the agent of the licence holder. Both are "
            "mostly the property manager. Known filing services are left out, but an agent can "
            "still be a law firm or another company that only takes in letters.",
            "owner": "Named as the company that holds the licence. This is often a company set up "
            "for one building. Private owners are left out.",
        },
        "DC Open Data. Creative Commons Attribution 4.0.",
    ),
    "denver": _Register(
        "Denver residential rental licences",
        "City and County of Denver",
        rental_registers.DENVER_LAYER,
        "Every address with an active rental licence in Denver. The city publishes neither units "
        "nor a manager, so sort and filter by properties.",
        {
            "owner": "The company that holds the licence. This is often a company set up for one "
            "building."
        },
        "City and County of Denver open data. Creative Commons Attribution 3.0.",
    ),
}
# The names in a row of a register. Only those of companies are shown.
_NAME_FIELDS = frozenset(
    "listed_as property_name owner owner_on_tax_roll agent registered_agent trading_name".split()
)
# In these registers property_name is the name of a building. A small one is often named after its
# owner, who can be a person.
_NAMED_BUILDINGS = frozenset(
    "hud-multifamily los-angeles-affordable chicago-affordable florida-apartments".split()
)
_FEWEST_UNITS_TO_NAME = 5
_BOROUGHS = ("MANHATTAN", "BRONX", "BROOKLYN", "QUEENS", "STATEN ISLAND")
_WHOLE = {
    "oregon": ("OREGON", "OR"),
    "new-york-city": ("NEW YORK", "NEW YORK CITY", "NYC", "NY"),
    "seattle": ("SEATTLE", "SEATTLE WA"),
    "florida-vacation-rentals": ("FLORIDA", "FL"),
    "florida-apartments": ("FLORIDA", "FL"),
    "nashville-short-term-rentals": ("NASHVILLE", "NASHVILLE TN", "DAVIDSON COUNTY"),
    "cleveland": ("CLEVELAND", "CLEVELAND OH"),
    "los-angeles-affordable": ("LOS ANGELES", "LOS ANGELES CA", "LA"),
    "chicago-affordable": ("CHICAGO", "CHICAGO IL"),
    "hud-multifamily": ("US", "USA", "UNITED STATES"),
    "minneapolis": ("MINNEAPOLIS", "MINNEAPOLIS MN"),
    "new-orleans-short-term-rentals": ("NEW ORLEANS", "NEW ORLEANS LA", "NOLA"),
    "bloomington-indiana": ("BLOOMINGTON", "BLOOMINGTON IN", "BLOOMINGTON INDIANA"),
    "philadelphia": ("PHILADELPHIA", "PHILADELPHIA PA", "PHILLY"),
    "washington-dc": ("WASHINGTON", "WASHINGTON DC", "DC", "DISTRICT OF COLUMBIA"),
    "denver": ("DENVER", "DENVER CO"),
}
# The registers of these cities give neither a ZIP code nor a part of the city.
_NO_PART = {
    "new-orleans-short-term-rentals": "New Orleans",
    "bloomington-indiana": "Bloomington",
}
# These registers cover one city and give no part of it by name.
_ZIP_ONLY = {
    "seattle": "Seattle",
    "nashville-short-term-rentals": "Nashville",
    "cleveland": "Cleveland",
    "los-angeles-affordable": "Los Angeles",
    "philadelphia": "Philadelphia",
    "denver": "Denver",
}

_LEGAL = frozenset(
    "LLC LC LLP LLLP LP PLLC PC PLC INC INCORPORATED CORP CORPORATION CO COMPANY LTD "
    "LIMITED".split()
)
_BUSINESS = _LEGAL | frozenset(
    "AGENCY ALLIANCE APARTMENT APARTMENTS APT APTS ASSET ASSETS ASSOC ASSOCIATE ASSOCIATES "
    "ASSOCIATION ASSOCS AUTHORITY BLDG BUILDING BUILDINGS CAPITAL CENTER CHURCH COLLEGE "
    "COMMUNITIES COMMUNITY CONCIERGE CONDO CONDOMINIUM CONDOMINIUMS CONDOS CONSTRUCTION "
    "CONSULTING COUNCIL DBA DEVELOPERS DEVELOPMENT ENTERPRISE ENTERPRISES EQUITIES EQUITY ESTATE "
    "ESTATES FOUNDATION GROUP GRP HDFC HEALTH HOLDING HOLDINGS HOMES HOSPITAL HOTEL HOUSING "
    "INTERNATIONAL INVESTMENT INVESTMENTS INVESTORS LEASING MGMT MGNT MGR MGT MINISTRIES MNGMT "
    "NYC ORGANIZATION OWNERS PARTNERS PARTNERSHIP PROGRAM PROJECT PROP PROPERTIES PROPERTY PROPS "
    "REALTIES REALTOR REALTORS REALTY RENTAL RENTALS RESIDENCE RESIDENCES RESIDENTIAL SERVICE "
    "SERVICES SHELTER SOCIETY SOLUTIONS SUITES SVCS SYSTEMS TEAM TENANTS UNIVERSITY USA "
    "VENTURES".split()
)
_PLACE_WORDS = frozenset(
    "AVE AVENUE BANK CARE CITY COUNTY COURT EAST FUND GARDEN GARDENS HEIGHTS HILLS HOME HOUSE "
    "LIVING MANOR NEW NORTH NY PARK PLACE PLAZA ROAD SCHOOL SOUTH SQUARE STATE STREET TERRACE THE "
    "TOWER TOWERS VILLAGE WEST".split()
)
# Words that only an organisation or a building has in its name.
_ORGANISED = frozenset(
    "ACADEMY ACCOUNTANTS ACCOUNTING ADVISERS ADVISORS AFFILIATES AFFORDABLE ALL AMERICA ARMS ART "
    "ARTS ASSEMBLY AT BALLARD BOARD BROKERAGE BRONX BROOKLYN BY CATHOLIC CDC CHARITIES CLUB "
    "CLUSTER COLLECTIVE COMMERCIAL COMMITTEE COMPANIES CONG CONGREGATION CONSULATE CONSULT "
    "CONSULTANTS CONTRACTING COOP COOPERATIVE COOPERATIVES CORNERSTONE DEPARTMENT DIOCESE "
    "ENDEAVORS EXCHANGE FACILITIES FEDERATION FLATS FOR GALLERY GLOBAL GUILD HANDYMAN HARDWARE "
    "HARLEM HEALTHCARE HFDC HOA HOMEOWNERS HOSPITALITY HOTELS HOUSES IGLESIA IMPROVEMENTS IN "
    "INDUSTRIES INN INSTITUTE JV LDC LIC LODGE LOFTS MAINTENANCE MANAGE MANAGERS MANHATTAN "
    "MARINA MARKET MARKETING MARKETPLACE MASJID METROPOLITAN MEWS MISSION MORTGAGE MOTEL "
    "NEIGHBORS NEIGHBORWORKS NETWORK NORTHWEST NW OF ON OPERATING ORCHARDS OREGON ORTHODOX "
    "PALACE PARC PARENTS "
    "PARISH PATHWAYS PHASE PLUMBING PM PMI PNW PRESERVATION PROJECTS QUEENS RE REAL "
    "REDEVELOPMENT REGENCY REHABILITATION RENTERS RENTING RESIDENTS RESOURCE RESOURCES RESTORE "
    "RETIREMENT RETREAT SEATTLE SECTION SEMINARY SERVICING SKYLINE STAY STAYS STORAGE STUDENT "
    "STUDIO STUDIOS SUMMIT TEMPLE TOWNHOMES TOWNHOUSE TOWNHOUSES TRADE TRADING TRAVEL TRIBES "
    "UNION UNITED UNITS UNIV URBAN US VACATION VACATIONS VETERANS VIEW VILLAS VOLUNTEERS "
    "WAREHOUSE WAREHOUSES WOMEN WORKS YESHIVA YESHIVAS YM YMCA YWCA".split()
)
# Such words are often run together or misspelt, as in SMITHREALTYLLC and CONDOMINUM.
_ORGANISED_PART = re.compile(
    r"LLC|INC$|CORP|REAL?TY|RELATY|REALESTATE|APARTM|PROPERT|CONDO|CONDIM|HOLDINGS|HOUSING"
    r"|MANA?N?A?GE|MGMN?T|ASSOI?C|NYC"
)
# These large managers have names that read like people.
_KNOWN = re.compile(
    r"BLANTON TURNER|BRIDGE MEADOWS|BROWN HARR?I[SD] STEVENS?|COLDWELL BANKER|CUSHMAN|GUMLEY"
    r"|LEMLE|NORRIS STEVENS"
    r"|WILLOW BRIDGE"
)
# MANAGMENT, MANGEMENT and MANAGEMNET are all in the registers.
_MANAGEMENT = re.compile(r"MGMT|MGN?T|MNGMT|MAN+A?GE?\w*M\w*")
_SHORT = {
    short: full
    for full, shorts in {
        "APARTMENTS": "APARTMENT APT APTS",
        "ASSOCIATES": "ASSOC ASSOCS",
        "DEVELOPMENT": "DEV",
        "GROUP": "GRP",
        "MANAGERS": "MANAGER",
        "PROPERTIES": "PROPS",
        "PROPERTY": "PROP",
        "REAL ESTATE": "RE",
        "SERVICES": "SER SERV SERVICE SVC SVCS",
    }.items()
    for short in shorts.split()
}
_NO_NAME = frozenset(
    "A ABOVE AGENT APPLICABLE AS AVAILABILITY AVAILABLE BOARD BUILDING BUILDINGS COMMUNITY "
    "CONTACT DIRECTORS EMPLOYED ENTER ESTATE HOME HOUSE INDIVIDUAL LANDLORD LAW LEASING LIFE "
    "MANAGED MANAGEMENT MANAGER MANAGERS MANAGING N NA NO NONE NOT OCCUPANT OF OFFICE OR OWNER "
    "OWNERS PRIVATE PROPERTIES PROPERTY RESIDENT RETIRED SAME SELECT SELF SITE SPACES SUPER "
    "SUPERINTENDENT TBD TENANT THE UNKNOWN WEB".split()
)
_SURNAMES = frozenset({"PARK", "WEST"})
_FIDUCIARY = re.compile(r"TRUSTEES?|RECEIVER|IRR\w*|RE?VOC\w*|TR")
_TRUST = re.compile(r"TRUSTS?")
# What a person left behind. REAL ESTATE OF NEW YORK is not one.
_ESTATE = re.compile(
    r"(?<!REAL )\b(?:LIFE )?ESTATE O[FD]\b|\bEST OF\b|^EST |^LIFE ESTATE|EXECUT(?:OR|RIX) "
    r"|TESTAMENT"
    r"|\bLW T OF\b|\bGUARDIAN OF\b|\bET AL\b|\bGRANTOR|\bLIVING TR\w*$|\bPERS RES\b|\bRLT$"
)
_CARE_OF = re.compile(r"(?i)[\s,:;-]*\bc/o\b[\s:.]*")
_EMAIL = re.compile(r"\S*@\S*\.")
_PHONE = re.compile(r"\(?\b\d{3}\)?[-. ]?\d{3}[-. ]?\d{4}\b")
_PERSON_SHAPE = re.compile(
    r"[A-Z]{3,} [A-Z]\.? [A-Z'-]{3,}|(?:[A-Z][. ] ?){1,2}[A-Z]{3,}"
    r"|[A-Z'-]+, ?[A-Z'-]+(?: [A-Z]\.?)?"
)

_FLOOR_NOTE = (
    "Every count is a floor. It covers only this register, so a manager can run more homes that "
    "are not in it. It is never a company total."
)
_OWNER_NOTE = (
    "The names here are owners. The key manager repeats the owner in each row, and nothing here "
    "says who manages the homes."
)
_NAME_NOTE = (
    "Managers are grouped by the words of their name. Case, punctuation, and, and endings such as "
    "LLC do not matter. Two companies can share a name and one company can use several, so each "
    "row is a candidate. A misspelt name is a row of its own. listed_as gives the names as "
    "published. For a building in care of a manager it gives only the manager."
)
_PEOPLE_NOTE = (
    "Private people are left out and only counted, and so are names that do not show whether they "
    "are a person or a company. Names are sorted by their words, so a company named like a person "
    "may be left out and a rare name may be kept."
)
_MISSING_NOTE = (
    "units_missing_for counts properties without a published unit count or with a count of 0. "
    "units_in_register is null when no property has one. That does not mean 0 homes."
)
_SHARED_NOTE = (
    "units_not_split_for counts those of them whose published count also covers homes outside this "
    "area, so it cannot be split by place."
)


class _Where(BaseModel, extra="forbid", str_strip_whitespace=True, frozen=True):
    registry: RegisterId = Field(
        description=(
            "Which register to read. florida-vacation-rentals is every licensed vacation rental "
            "in the state. florida-apartments is every licensed apartment building there. "
            "nashville-short-term-rentals is permitted homes. new-york-city is registered "
            "apartment buildings and rented houses. seattle and cleveland are registered rental "
            "homes. oregon, los-angeles-affordable and chicago-affordable are affordable housing. "
            "hud-multifamily is every property in the United States that HUD insures or helps to "
            "pay for. minneapolis, bloomington-indiana, philadelphia, washington-dc and denver are "
            "licensed rental homes. new-orleans-short-term-rentals is licensed vacation homes."
        )
    )
    place: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "Part of the register's area. For oregon a city such as Salem or a county such as "
            "Lane County. For Florida a city or county such as Osceola County. For new-york-city "
            "a borough such as Brooklyn. For chicago-affordable a community area such as Uptown. "
            "For hud-multifamily a state such as Texas, or a city with its state, such as Dallas "
            "TX. For minneapolis a neighborhood or community such as Northeast. For "
            "washington-dc a ward such as Ward 2. Leave it out for all."
        ),
    )
    zip_code: str | None = Field(
        default=None, pattern=r"^\d{5}$", description="Five-digit ZIP code of the properties."
    )
    role: Role = Field(
        default="manager",
        description=(
            "manager for the company that runs the property, or owner for the company that owns "
            "it. oregon, new-york-city, nashville-short-term-rentals, "
            "new-orleans-short-term-rentals, cleveland, minneapolis, washington-dc and "
            "bloomington-indiana name both. philadelphia names the owner, and a manager only "
            "where it is the owner or its agent. denver names an owner only. The others name a "
            "manager only."
        ),
    )

    licence: Literal["collective", "group", "single"] | None = Field(
        default=None,
        description=(
            "Only for florida-vacation-rentals. collective keeps the licences of rental managers, "
            "which cover homes at different addresses, and leaves out resorts and owners."
        ),
    )

    @model_validator(mode="after")
    def _fits_register(self) -> _Where:
        if self.licence and self.registry != "florida-vacation-rentals":
            raise ValueError("licence works with registry florida-vacation-rentals only")
        if self.role not in REGISTERS[self.registry].roles:
            other = "manager" if self.role == "owner" else "owner"
            raise ValueError(
                f"The {self.registry.partition('-')[0].title()} register names no {self.role}. "
                f"Use role {other}"
            )
        if (self.area or self.zip_code) and (city := _NO_PART.get(self.registry)):
            raise ValueError(
                f"The {city} register gives no part of {city}. Leave out place and zip_code"
            )
        if self.zip_code and self.registry == "minneapolis":
            raise ValueError("The Minneapolis register gives no ZIP code. Use place instead")
        if self.area and (city := _ZIP_ONLY.get(self.registry)):
            raise ValueError(f"The {city} register covers {city} only. Use zip_code instead")
        if self.area and self.registry == "new-york-city" and self.area not in _BOROUGHS:
            raise ValueError("Use Manhattan, Bronx, Brooklyn, Queens or Staten Island")
        return self

    @property
    def area(self) -> str:
        """The place in capitals, or nothing when it is the whole register."""
        name = " ".join(_words(self.place or "")).removeprefix("THE ")
        return "" if name in _WHOLE[self.registry] else name


class ManagerSearch(_Where, frozen=True):
    min_units: int | None = Field(
        default=None, ge=1, le=1_000_000, description="Fewest units in this register."
    )
    max_units: int | None = Field(
        default=None,
        ge=1,
        le=1_000_000,
        description="Most units in this register. The company may still run more elsewhere.",
    )
    min_properties: int | None = Field(
        default=None, ge=1, le=100_000, description="Fewest properties in this register."
    )
    max_properties: int | None = Field(
        default=None, ge=1, le=100_000, description="Most properties in this register."
    )
    sort: Literal["units", "properties"] = Field(
        default="units", description="Rank by units or by number of properties."
    )
    limit: int = Field(default=20, ge=1, le=100, description="How many managers to return.")
    offset: int = Field(default=0, ge=0, le=50_000, description="How many managers to skip.")

    @model_validator(mode="after")
    def _ordered(self) -> ManagerSearch:
        for least, most in (
            (self.min_units, self.max_units),
            (self.min_properties, self.max_properties),
        ):
            if least and most and least > most:
                raise ValueError("The minimum is above the maximum")
        return self


class ManagerProperties(_Where, frozen=True):
    manager: str = Field(
        min_length=2,
        max_length=150,
        description="Company name in any spelling, such as FirstService Residential.",
    )
    limit: int = Field(default=20, ge=1, le=100, description="How many properties to return.")
    offset: int = Field(default=0, ge=0, le=20_000, description="How many properties to skip.")

    @field_validator("manager")
    @classmethod
    def _has_words(cls, value: str) -> str:
        if len(_key(value)) < 2:
            raise ValueError("Use the name of a company")
        return value


class _Count(NamedTuple):
    """``counted`` is the number of properties with a unit count that can be used.

    ``shared`` is the number of the others whose published count also covers homes elsewhere.
    """

    properties: int = 0
    units: int = 0
    counted: int = 0
    rooms: int = 0
    shared: int = 0

    @property
    def is_part(self) -> bool:
        """Whether the units can be more than what is known."""
        return self.counted < self.properties


def _sum(counts: Iterable[_Count]) -> _Count:
    return _Count(*map(sum, zip(_Count(), *counts, strict=True)))


def _published(count: _Count) -> Facts:
    missing = count.properties - count.counted
    return {
        "properties_in_register": count.properties,
        "units_in_register": count.units if count.counted else None,
        **({"rooms_in_register": count.rooms} if count.rooms else {}),
        **({"units_missing_for": missing} if missing else {}),
        **({"units_not_split_for": count.shared} if count.shared else {}),
    }


@dataclass(slots=True)
class _Read:
    """One register. A ref is a registration, a project or a name, whatever it counts by."""

    counts: dict[str, _Count] = field(default_factory=dict)
    companies: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    people: set[str] = field(default_factory=set)
    left_out: dict[str, list[_Count]] = field(default_factory=lambda: defaultdict(list))
    rows: dict[str, list[Row]] = field(default_factory=dict)
    # How many sites a project has, also outside the place.
    sites: dict[str, int] = field(default_factory=dict)
    # What could not be read now, in words.
    unread: list[str] = field(default_factory=list)
    listed: dict[str, Holding] = field(default_factory=dict)
    # Other names of the same companies, such as a trading name, and what each one is.
    others: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    means: dict[str, str] = field(default_factory=dict)
    urls: list[str] = field(default_factory=list)
    updated: dict[str, JsonValue] = field(default_factory=dict)

    def share(self, named: Mapping[str, Mapping[str, str]]) -> None:
        """Give each ref to the companies among its names, else count it as left out."""
        kinds = {name: kind for names in named.values() for name, kind in names.items()}
        firms = {_key(name) for name, kind in kinds.items() if kind == "company"}
        # Acme Baker can be anyone, but not when Acme Baker LLC is in the same register.
        known = {name for name, kind in kinds.items() if kind == "unclear" and _key(name) in firms}
        for ref, names in named.items():
            companies = [name for name, kind in names.items() if kind == "company" or name in known]
            for name in companies:
                self.companies[name].add(ref)
            private = {name for name, kind in names.items() if kind in ("person", "unclear")}
            self.people |= private - known
            if not companies:
                held = set(names.values())
                reasons = {"person": "private_person", "unclear": "unclear_name"}
                reason = next((why for kind, why in reasons.items() if kind in held), "no_name")
                self.left_out[reason].append(self.counts[ref])


@dataclass(slots=True)
class _Manager:
    key: str
    names: list[tuple[str, _Count]]
    refs: set[str]
    count: _Count

    def facts(self, role: Role) -> Facts:
        return {
            "manager": self.names[0][0],
            **({"owner": self.names[0][0]} if role == "owner" else {}),
            "role": role,
            "count_is": "a floor",
            **_published(self.count),
            "listed_as": [{"name": name, **_published(count)} for name, count in self.names[:10]],
            **({"more_spellings": len(self.names) - 10} if len(self.names) > 10 else {}),
        }

    def more(self, read: _Read) -> Facts:
        """What a register with one row per licence also tells about a company."""
        held = [read.listed[ref] for ref in self.refs if ref in read.listed]
        if not held:
            return {}
        kinds: dict[str, int] = defaultdict(int)
        for holding in held:
            if holding.kind and holding.units:
                kinds[f"{holding.kind}_licences"] += holding.units
        firms = [
            other.name
            for holding in held
            for other in holding.others
            if other.means not in (BUILDING, TAX_ROLL)
            and _key(other.name) != self.key
            and _kind(other.name) == "company"
        ]
        return _filled(
            {
                "also_named": most_common(firms, 5, _key),
                "units_by_licence": cast(JsonValue, dict(sorted(kinds.items()))) or None,
                "offices": most_common(holding.office for holding in held),
                "phones": most_common(holding.phone for holding in held),
            }
        )


@lru_cache(maxsize=1)
def _given_names() -> frozenset[str]:
    path = resources.files("pergamon.data").joinpath("rental_managers_given_names.json")
    return frozenset(json.loads(path.read_text(encoding="utf-8"))["names"].split())


def _clean(text: str) -> str:
    return " ".join(_PHONE.sub("", text).split())


@lru_cache(maxsize=250_000)
def _kind(name: str, *, person_field: bool = False) -> str:
    """company, person, unclear or none. ``person_field`` is for a column mostly of people."""
    words = _words(name)
    held = set(words)
    letters = re.findall("[A-Z]", "".join(words))
    if len(letters) < 3 or held <= _NO_NAME or _EMAIL.search(name):
        return "none"
    if held & _LEGAL or any(re.search(r"(?:LLC|INC|CORP)$", word) for word in words):
        return "company"
    given = _given_names()
    plain = " ".join(words)
    if _ESTATE.search(plain) or words[-1] == "ESTATE" and words[-2:-1] != ["REAL"]:
        return "person"
    if words[-1] == "LIVING" and held & given:
        return "person"
    # Essex Property Trust is a company. Other trusts mostly hold the home of one family.
    trust = any(_TRUST.fullmatch(word) for word in words)
    family = bool(held & (given | {"FAMILY"})) or not held & _BUSINESS
    if any(_FIDUCIARY.fullmatch(word) for word in words) or trust and family:
        return "person"
    if held & _BUSINESS or any(_MANAGEMENT.fullmatch(word) for word in words):
        return "company"
    # Steve West and The Victor A Example are people. Allen Street and The Henry are buildings.
    named = words[0] in given and (person_field or len(words) < 4 and words[-1] in _SURNAMES)
    named |= words[0] == "THE" and len(words) == 4 and words[1] in given and len(words[2]) == 1
    if held & _PLACE_WORDS and not named:
        return "company"
    if person_field or named:
        return "person"
    if _KNOWN.search(plain) or words[0] not in given and re.search(r"\d", plain):
        return "company"
    pair = re.search(r"&|/|\+|\bAND\b", name.upper())
    after = _words(name.partition(",")[2])[:1]
    # Two surnames such as Baker & Stone can be a firm or a couple.
    couple = pair and len(words) - ("AND" in held) < 3
    likely = set() if couple else held if pair else {words[0], *after}
    if len(words) <= 6 and (likely & given or _PERSON_SHAPE.fullmatch(name.upper())):
        return "person"
    if held & _ORGANISED or any(_ORGANISED_PART.search(word) for word in words):
        return "company"
    return "company" if len(words) == 1 else "unclear"


def _in_care(name: str, role: Role) -> str:
    """The manager in Acme Apartments C/O Example Management, or the owner before the C/O."""
    before, *after = (part.strip() for part in _CARE_OF.split(name))
    if not after:
        return name
    if role == "owner":
        return before or after[-1]
    firm = _kind(after[-1]) == "company" and not after[-1][:1].isdigit()
    return after[-1] if firm or not before else before


def _name_words(name: str) -> list[str]:
    """The words that tell a company apart, without brackets and a legal ending."""
    words = _words(re.sub(r"\([^)]*\)?", " ", name)) or _words(name)
    words = [
        "MANAGEMENT" if _MANAGEMENT.fullmatch(word) else _SHORT.get(word, word)
        for word in (words[1:] if words[:1] == ["THE"] else words)
        if word != "AND" or len(words) < 2
    ]
    while len(words) > 1 and words[-1] in _LEGAL:
        words.pop()
    return " ".join(words).replace("NEW YORK", "NY").split()


@lru_cache(maxsize=250_000)
def _key(name: str) -> str:
    """R.E.M. Residential, REM RESIDENTIAL LLC and RemResidential read the same."""
    return "".join(_name_words(name))


def _managers(read: _Read) -> list[_Manager]:
    groups: dict[str, dict[str, set[str]]] = defaultdict(dict)
    for name, refs in read.companies.items():
        groups[_key(name)][name] = refs
    managers = []
    for key, names in groups.items():
        listed = [(name, _sum(read.counts[ref] for ref in refs)) for name, refs in names.items()]
        listed.sort(key=lambda item: (-item[1].units, -item[1].properties, item[0]))
        refs = set().union(*names.values())
        count = _sum(read.counts[ref] for ref in refs) if len(names) > 1 else listed[0][1]
        managers.append(_Manager(key, listed, refs, count))
    return managers


def _number(text: str) -> int:
    try:
        return int(float(text or 0))
    except ValueError:
        raise UpstreamError("The publisher sent a count that is not a number") from None


def _quoted(values: Iterable[str]) -> str:
    return ", ".join("'" + value.replace("'", "''") + "'" for value in values)


def _parse(result: HttpResult, columns: Sequence[str]) -> list[list[str]]:
    """The rows of a CSV answer. Any other answer has another first line."""
    rows = list(csv.reader(io.StringIO(result.text.removeprefix("\ufeff"), newline="")))
    if not rows or rows[0] != list(columns) or any(len(row) != len(columns) for row in rows):
        raise UpstreamError(
            "The publisher did not send the expected table", upstream_status=result.status_code
        )
    if len(rows) > _MOST_ROWS:
        raise UpstreamError("The publisher's table is larger than this source can read")
    return rows[1:]


def _updated(result: HttpResult) -> str | None:
    stamp = result.header("x-soda2-truth-last-modified") or result.header("last-modified")
    try:
        return parsedate_to_datetime(stamp).date().isoformat() if stamp else None
    except ValueError:
        return None


def _today() -> date:
    return datetime.now(UTC).date()


def _filled(facts: Facts) -> Facts:
    return {name: value for name, value in facts.items() if value not in (None, "", [])}


class RentalManagersAdapter(SourceAdapter):
    provider_id = "rental-managers"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        # Until when an answer is good, when it was read, and the answer.
        self._kept: OrderedDict[str, tuple[float, datetime, HttpResult]] = OrderedDict()
        self._memory = Memory(_KEPT_SECONDS)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Rental property managers",
            description=(
                "Companies that manage rental homes and apartments, with their buildings and "
                "units, from public registers. HUD multifamily housing in every state, vacation "
                "rentals and apartments in Florida, short-term rentals in Nashville and New "
                "Orleans, and rentals in NYC, Seattle, Cleveland, Minneapolis, Washington DC, "
                "Denver and other places. Counts cover one register and are a floor. Also state "
                "real estate firm licences, which rental managers need."
            ),
            homepage=REGISTERS["seattle"].page,
            license=" ".join(f"{r.name}: {r.license}" for r in REGISTERS.values()),
            attribution="; ".join(r.publisher for r in REGISTERS.values()),
            capabilities=(
                CapabilityDescriptor(
                    id="managers.search",
                    summary=(
                        "Which property managers or vacation rental companies manage the most "
                        "homes, apartments or units in a US state (HUD housing), Florida, NYC, "
                        "Seattle, Minneapolis, New Orleans, Washington DC or another city "
                        "register? Ranks them by units and properties, with a minimum and maximum."
                    ),
                    input_model=ManagerSearch,
                ),
                CapabilityDescriptor(
                    id="managers.properties",
                    summary=(
                        "How many units, doors or vacation rental homes does this property "
                        "manager run in one public register, and which buildings are they?"
                    ),
                    input_model=ManagerProperties,
                ),
                CapabilityDescriptor(
                    id="licences.search",
                    summary=(
                        "Does this property management company hold the state real estate licence "
                        "that renting for others takes? Looks up firm licences by name or city in "
                        "Virginia, Florida, Colorado, New York, Texas, Illinois, Delaware and "
                        "Connecticut."
                    ),
                    input_model=LicenceSearch,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"managers.search", "managers.properties", "licences.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "managers.search" and isinstance(options, ManagerSearch):
            return await self._search(options)
        if capability_id == "managers.properties" and isinstance(options, ManagerProperties):
            return await self._properties(options)
        if capability_id == "licences.search" and isinstance(options, LicenceSearch):
            return await self._licences(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    # ------------------------------------------------------------ the two answers

    async def _search(self, options: ManagerSearch) -> AdapterResult:
        read = await self._read(options)

        def within(number: int, least: int | None, most: int | None) -> bool:
            return (least or 0) <= number <= (most or number)

        by_units = bool(options.min_units or options.max_units)
        everyone = _managers(read)
        found = []
        unknown = too_few = at_most = 0
        for manager in everyone:
            count = manager.count
            if not within(count.properties, options.min_properties, options.max_properties):
                continue
            if by_units and not count.counted:
                unknown += 1
            elif within(count.units, options.min_units, options.max_units):
                found.append(manager)
                at_most += bool(options.max_units) and count.is_part
            elif count.is_part and count.units < (options.min_units or 0):
                too_few += 1
        first, second = (1, 0) if options.sort == "units" else (0, 1)
        found.sort(key=lambda m: (-m.count[first], -m.count[second], m.names[0][0]))
        shown = found[options.offset : options.offset + options.limit]
        managers = [
            {"rank": rank, **manager.facts(options.role), **manager.more(read)}
            for rank, manager in enumerate(shown, options.offset + 1)
        ]
        return self._result(
            options,
            read,
            {
                "managers": cast(JsonValue, managers),
                "managers_found": len(found),
                "managers_in_area": len(everyone),
                **({"managers_without_units_left_out": unknown} if unknown else {}),
                **({"managers_with_partial_units_left_out": too_few} if too_few else {}),
                **({"managers_with_partial_units_kept": at_most} if at_most else {}),
                "left_out": self._left_out(read),
            },
            [
                *self._unit_filter_notes(unknown, too_few, at_most),
                _NAME_NOTE,
                _PEOPLE_NOTE,
            ],
            [self._organization(options, read, manager) for manager in shown],
            len(found),
        )

    @staticmethod
    def _unit_filter_notes(unknown: int, too_few: int, at_most: int) -> list[str]:
        """What min_units and max_units could not judge, as some properties have no unit count."""
        notes = []
        if unknown:
            notes.append(
                f"{unknown} managers have no unit count that can be used. min_units and max_units "
                "leave them out, and they may fit. Use min_properties for them."
            )
        if too_few:
            notes.append(
                f"{too_few} managers have a unit count for some of their properties only, and it "
                "is below min_units. They are left out, and they may fit."
            )
        if at_most:
            notes.append(
                f"{at_most} of the managers found have a unit count for some of their properties "
                "only, so they may be above max_units. units_missing_for marks them."
            )
        return notes

    async def _licences(self, options: LicenceSearch) -> AdapterResult:
        register = rental_licences.REGISTERS[options.state]
        found = await rental_licences.read_licences(options, self._http, self.provider_id)
        asked = _key(options.name) if options.name else ""
        firms = [row for row in found.licences if _kind(row.name) != "person"]

        def same(row: Licence) -> bool:
            return bool(asked) and asked in (_key(row.name), _key(row.also))

        today = _today().isoformat()
        current = rental_licences.is_current
        firms.sort(
            key=lambda row: (not same(row), not current(row, today), row.name.upper(), row.number)
        )
        shown = firms[options.offset : options.offset + options.limit]
        end = options.offset + len(shown)
        rows: list[Facts] = []
        for row in shown:
            facts = _filled(cast(Facts, row._asdict()))
            if asked:
                match = "same name" if same(row) else "name holds these words"
                facts = {"match": match, **facts}
            rows.append({**facts, "current": current(row, today)})
        return AdapterResult(
            data={
                "state": options.state,
                "licence_that_covers_it": register.licence,
                "law": register.law,
                "publisher": register.publisher,
                "licences": cast(JsonValue, rows),
                "licences_found": len(firms),
                "private_names_left_out": len(found.licences) - len(firms),
                "publisher_updated": found.updated,
                "notes": rental_licences.notes(options, len(firms)),
            },
            source_urls=[*found.urls, register.page],
            page=Page(total=len(firms), next_cursor=str(end) if end < len(firms) else None),
            primitives=[
                Organization(
                    id=f"{self.provider_id}:licence:{options.state}:{row.number}",
                    provider=self.provider_id,
                    title=row.name,
                    name=row.name,
                    industry="Real estate",
                    url=row.record_url,
                    summary=(
                        f"{row.kind}, {row.status}, {register.publisher}. "
                        + ("" if current(row, today) else "This licence is not current. ")
                        + "It does not show that the firm manages rentals, or how many."
                    ),
                    attributes={**facts, "licensing_state": options.state},
                )
                for row, facts in zip(shown, rows, strict=True)
            ],
            license="Public record of the state.",
            attribution=register.publisher,
        )

    async def _properties(self, options: ManagerProperties) -> AdapterResult:
        read = await self._read(options)
        asked, key = set(_name_words(options.manager)), _key(options.manager)

        def matches(name: str) -> bool:
            listed = _key(name)
            return (
                listed == key
                or asked <= set(_name_words(name))
                or (len(key) > 4 and listed.startswith(key))
            )

        # A trading name is asked for more often than the company behind it.
        for name, refs in read.others.items():
            if matches(name) or _key(name) == key:
                if name in read.companies:
                    read.means[name] = f"name on the licence or {read.means[name]}"
                read.companies[name] |= refs
        read.companies = {name: refs for name, refs in read.companies.items() if matches(name)} | {
            # Every spelling of a name that fits, also one whose words are split elsewhere.
            name: refs
            for name, refs in read.companies.items()
            if _key(name) == key
        }
        found = _managers(read)
        found.sort(key=lambda m: (m.key != key, -m.count.units, -m.count.properties, m.key))
        same = [manager for manager in found if manager.key == key]
        if not same and len(found) > _MOST_CANDIDATES:
            raise InvalidOptions(
                f"{options.manager!r} fits {len(found)} managers. Use more words of the name."
            )
        chosen = same or found
        try:
            rows, listed = await self._rows(options, read, chosen), True
        except UpstreamError:
            if options.offset:
                raise  # Without the buildings a later page has nothing to give.
            rows, listed = [], False
            read.unread.append(
                "The buildings could not be read now, so properties is empty. The counts are "
                "whole. Try the same call again."
            )
        if options.role == "owner":
            for row in rows:
                row["owner"] = row.get("manager")
        withheld = sum("names_withheld" in row for row in rows)
        people = sum(matches(name) for name in read.people)
        total = _sum(read.counts[ref] for ref in {ref for m in chosen for ref in m.refs})
        candidates = [
            {
                "match": "same name" if manager.key == key else "name holds these words",
                "properties_listed_below": manager in chosen,
                **self._named_as(read, manager),
                **manager.facts(options.role),
                **manager.more(read),
            }
            for manager in found[:_MOST_CANDIDATES]
        ]
        notes = [*read.unread, _NAME_NOTE]
        if withheld:
            notes.append(
                f"At {withheld} of the properties shown, names are left out, as they are or may be "
                "those of private people. names_withheld says which."
            )
        if people:
            notes.append(
                f"{people} names with these words are left out, as they are or may be private "
                "people."
            )
        if not found:
            notes.append(
                "No company with this name is in this register and place. It may still manage "
                "homes that the register does not hold."
            )
        elif len(found) > len(same) > 0:
            notes.append("properties covers the same name only. Ask again for another candidate.")
        result = self._result(
            options,
            read,
            {
                "candidates": cast(JsonValue, candidates),
                "candidates_found": len(found),
                "private_names_left_out": people,
                "properties": cast(JsonValue, rows),
                "properties_found": total.properties,
            },
            notes,
            [
                *(
                    self._organization(
                        options,
                        read,
                        manager,
                        "same name" if manager.key == key else "name holds these words",
                    )
                    for manager in chosen
                ),
                *(self._place(options, read, row) for row in rows),
            ],
            total.properties,
        )
        if not listed:  # The next page would skip the buildings of this one.
            result.page = Page(total=total.properties)
        return result

    @staticmethod
    def _named_as(read: _Read, manager: _Manager) -> Facts:
        means = {read.means[name] for name, _ in manager.names if name in read.means}
        return {"name_is": " or ".join(sorted(means))} if means else {}

    # ------------------------------------------------------------ reading the registers

    async def _table(
        self,
        host: str,
        table: str,
        columns: Mapping[str, str],
        rest: str,
        read: _Read,
        *,
        keep: bool = False,
        may_be_empty: bool = False,
    ) -> list[list[str]]:
        """Ask a portal for named columns. Large answers are kept so that a next page is quick."""
        chosen = ", ".join(
            name if name == value else f"{value} as {name}" for name, value in columns.items()
        )
        url = f"https://{host}/resource/{table}.csv"
        query = f"select {chosen} {rest}"
        if "limit" not in rest:
            query += f" limit {_MOST_ROWS}"
        kept = self._kept.get(url + query)
        if kept is not None and kept[0] >= time.monotonic():
            ends, read_at, result = kept
            note_held(read_at)
        else:
            ends = time.monotonic() + _KEPT_SECONDS
            result = await self._http.get(
                url,
                allowed_hosts=(host,),
                params={"$query": query},
                timeout_seconds=_TIMEOUT_SECONDS,
            )
            ensure_success(result, provider=self.provider_id)
            read_at = datetime.now(UTC)
        rows = await asyncio.to_thread(_parse, result, list(columns))
        if not rows and not may_be_empty:
            raise UpstreamError("The publisher sent an empty table where rows are always listed")
        if keep:
            self._kept[url + query] = (ends, read_at, result)
            while len(self._kept) > _KEPT_TABLES:
                self._kept.popitem(last=False)
        read.urls.append(result.url)
        read.updated[table] = _updated(result)
        return rows

    async def _read(self, options: _Where) -> _Read:
        if options.registry == "oregon":
            return await self._read_oregon(options)
        if options.registry == "seattle":
            return await self._read_seattle(options)
        if options.registry == "new-york-city":
            return await self._read_new_york(options)
        return await self._read_listed(options)

    async def _read_listed(self, options: _Where) -> _Read:
        """A register with one row per licence, project or registration."""
        read = _Read()

        async def table(host: str, name: str, columns: Sequence[str]) -> list[Row]:
            rows = await self._table(
                host, name, {column: column for column in columns}, "order by :id", read, keep=True
            )
            return [dict(zip(columns, row, strict=True)) for row in rows]

        area = Area(options.area, options.zip_code, options.place)
        found = await read_holdings(
            options.registry, options.role, area, self._http, table, self._memory
        )
        read.urls += found.urls
        read.updated |= found.updated
        named: dict[str, dict[str, str]] = {}
        for holding in found.held:
            if options.licence and holding.kind != options.licence:
                continue
            known = holding.properties if holding.counted is None else holding.counted
            count = _Count(
                holding.properties,
                holding.units or 0,
                known if holding.units else 0,
                shared=holding.properties if holding.shared else 0,
            )
            if holding.lapsed:
                read.left_out[holding.lapsed].append(count)
                continue
            read.counts[holding.ref] = count
            read.listed[holding.ref] = holding
            names = {}
            for name, person_field, company in holding.names:
                name = _in_care(_clean(name), options.role)
                names[name] = "company" if company else _kind(name, person_field=person_field)
            # An agent who holds a licence in person often trades under a company name.
            others = [(_in_care(_clean(name), "manager"), means) for name, means in holding.others]
            # A licence for many homes has the trading name of a business, however it sounds.
            sure = ("company", "unclear") if holding.kind == "collective" else ("company",)
            firms = [(name, means) for name, means in others if _kind(name) in sure]
            if "company" not in names.values():
                # The office and phone are those of a person.
                holding.office = holding.phone = ""
                if holding.kind in ("collective", "group"):
                    names |= {name: "company" for name, _ in firms[:1]}
            for name, means in firms:
                if name not in names:
                    read.others[name].add(holding.ref)
                    read.means[name] = means
            named[holding.ref] = names
        read.share(named)
        return read

    async def _read_oregon(self, options: _Where) -> _Read:
        read = _Read()
        column = "management_name" if options.role == "manager" else "owner_name"
        fields = (
            "property_name location_name address city zip_code county scattered_single_site status "
            "property_type year_built owner_type total_units"
        ).split()
        columns = [column, *fields]
        table = await self._table(
            OREGON,
            _HOUSING,
            {name: name for name in columns},
            "order by property_name, location_name, address",
            read,
            keep=True,
        )
        rows = [dict(zip(["name", *fields], row, strict=True)) for row in table]
        inside = self._inside_oregon(options, rows)
        projects: dict[str, list[Row]] = defaultdict(list)
        for row in rows:
            row["name"] = _in_care(_clean(row["name"]), options.role)
            site = [row["property_name"] or row["address"], row["total_units"], row["name"]]
            # Each site of a scattered project can repeat the total of the project.
            if row["scattered_single_site"] != "Scattered":
                site += [row["address"], row["city"]]
            if row["status"] == "Active":
                projects[json.dumps(site)].append(row)
            elif inside(row):
                units = _number(row["total_units"])
                read.left_out["not_finished"].append(_Count(1, units, int(units > 0)))
        named: dict[str, dict[str, str]] = {}
        for ref, held in projects.items():
            here = [row for row in held if inside(row)]
            if not here:
                continue
            sites = len({(row["address"], row["city"]) for row in here})
            units = _number(held[0]["total_units"])
            # The units of a project that is partly elsewhere cannot be split.
            read.counts[ref] = (
                _Count(sites, units, sites if units else 0)
                if len(here) == len(held)
                else _Count(sites, shared=sites if units else 0)
            )
            read.sites[ref] = len({(row["address"], row["city"]) for row in held})
            read.rows[ref] = here
            named[ref] = {held[0]["name"]: _kind(held[0]["name"])}
        read.share(named)
        return read

    @staticmethod
    def _inside_oregon(options: _Where, rows: list[Row]) -> Callable[[Row], bool]:
        def fold(text: str) -> str:
            return " ".join(_words(text))

        def by_zip(row: Row) -> bool:
            return options.zip_code is None or row["zip_code"].startswith(options.zip_code)

        area = options.area
        if not area:
            return by_zip
        for column, name in (("city", area), ("county", area.removesuffix(" COUNTY"))):
            if any(fold(row[column]) == name for row in rows):
                return lambda row: fold(row[column]) == name and by_zip(row)
        raise InvalidOptions(
            f"No property in this register is in {options.place}. Use a city or county in Oregon."
        )

    async def _read_new_york(self, options: _Where) -> _Read:
        read = _Read()
        owner = options.role == "owner"
        types = ("CorporateOwner", "IndividualOwner", "JointOwner") if owner else ("Agent",)
        contacts, valid, buildings = await asyncio.gather(
            self._table(
                NEW_YORK,
                _CONTACTS,
                {
                    "registrationid": "registrationid",
                    "corporationname": "corporationname",
                    "own_name": "upper(corporationname) = upper(firstname || ' ' || lastname)",
                },
                f"where type in ({_quoted(types)})",
                read,
                keep=True,
            ),
            self._table(
                NEW_YORK,
                _REGISTRATIONS,
                {"registrationid": "registrationid"},
                f"where registrationenddate >= '{_today().isoformat()}'",
                read,
                keep=True,
            ),
            self._table(
                NEW_YORK,
                _BUILDINGS,
                {
                    "registrationid": "registrationid",
                    "properties": "count(*)",
                    "units": "sum(legalclassa)",
                    "counted": "sum(case(legalclassa > 0 or legalclassb > 0, 1, true, 0))",
                    "rooms": "sum(legalclassb)",
                },
                f"where {self._new_york_buildings(options)} group by registrationid",
                read,
                keep=True,
                may_be_empty=options.zip_code is not None,
            ),
        )
        current = {row[0] for row in valid}
        names: dict[str, dict[str, str]] = defaultdict(dict)
        for ref, listed, own_name in contacts:
            name = _in_care(_clean(listed), options.role)
            # A contact without a company name is a person whose name is not asked for.
            kind = "person" if own_name == "true" or not name else _kind(name)
            names[ref][name] = kind
        for ref, *numbers in buildings:
            count = _Count(*map(_number, numbers))
            if ref in current:
                read.counts[ref] = count
            else:
                read.left_out["registration_ran_out"].append(count)
        read.share({ref: names.get(ref, {}) for ref in read.counts})
        return read

    @staticmethod
    def _new_york_buildings(options: _Where) -> str:
        # Hundreds of public housing buildings share one registration that names other agents.
        clauses = ["recordstatus = 'Active'", "registrationid > 0", "managementprogram != 'NYCHA'"]
        if options.area:
            clauses.append(f"boro = {_quoted([options.area])}")
        if options.zip_code:
            clauses.append(f"zip = {_quoted([options.zip_code])}")
        return " and ".join(clauses)

    async def _read_seattle(self, options: _Where) -> _Read:
        read = _Read()
        table = await self._table(
            SEATTLE,
            _RENTALS,
            {
                "propertycontactname": "propertycontactname",
                "properties": "count(*)",
                "units": "sum(rentalhousingunits)",
                "counted": "sum(case(rentalhousingunits > 0, 1, true, 0))",
            },
            f"where {self._seattle_rentals(options)} group by propertycontactname",
            read,
            keep=True,
            may_be_empty=options.zip_code is not None,
        )
        for listed, *numbers in table:
            read.counts[listed] = _Count(*map(_number, numbers))
        read.share({listed: dict([self._seattle_contact(listed)]) for listed in read.counts})
        return read

    @staticmethod
    def _seattle_rentals(options: _Where) -> str:
        active = "statuscurrent = 'Active Registration'"
        if options.zip_code:
            active += f" and starts_with(originalzip, {_quoted([options.zip_code])})"
        return active

    @staticmethod
    def _seattle_contact(listed: str) -> tuple[str, str]:
        """The city writes a company as "Acme , Acme" or "Acme , Jane Doe" and a person once."""
        half = (len(listed) - 3) // 2
        if half > 0 and listed == f"{listed[:half]} , {listed[:half]}":
            name, person_field = listed[:half], False
        else:
            name, comma, _ = listed.partition(" , ")
            person_field = not comma
        name = _in_care(_clean(name), "manager")
        return name, _kind(name, person_field=person_field)

    # ------------------------------------------------------------ the buildings of a manager

    async def _rows(
        self, options: ManagerProperties, read: _Read, chosen: list[_Manager]
    ) -> list[Facts]:
        """One page of buildings, largest first."""
        managers = {ref: manager.names[0][0] for manager in chosen for ref in manager.refs}
        refs = sorted(managers, key=lambda ref: (-read.counts[ref].units, ref))
        if not refs:
            return []
        if options.registry == "seattle":
            return await self._seattle_rows(options, read, managers)
        window, skipped = [], 0
        wanted = options.offset + options.limit
        before = 0
        for ref in refs:
            size = read.counts[ref].properties
            if before + size <= options.offset:
                skipped += size
            elif before < wanted:
                window.append(ref)
            before += size
        if not window:
            return []
        if options.registry == "oregon":
            rows = self._oregon_rows(read, window, managers)
        elif options.registry == "new-york-city":
            rows = await self._new_york_rows(options, read, window, managers)
        else:
            rows = [
                {"manager": managers[ref], **self._without_people(options.registry, row)}
                for ref in window
                for row in read.listed[ref].rows()
            ]
        return rows[options.offset - skipped : wanted - skipped]

    @staticmethod
    def _without_people(registry: str, row: Facts) -> Facts:
        """A row without the names that are or may be those of private people, which it lists."""
        units = row.get("units")
        building = registry in _NAMED_BUILDINGS and (
            isinstance(units, int) and units >= _FEWEST_UNITS_TO_NAME
        )
        withheld = [
            name
            for name, value in row.items()
            if name in _NAME_FIELDS
            and not (building and name == "property_name")
            and _kind(str(value)) != "company"
        ]
        shown = {name: value for name, value in row.items() if name not in withheld}
        return shown | ({"names_withheld": cast(JsonValue, withheld)} if withheld else {})

    @staticmethod
    def _oregon_rows(read: _Read, refs: list[str], managers: Mapping[str, str]) -> list[Facts]:
        rows: list[Facts] = []
        for ref in refs:
            sites = {(row["address"], row["city"]): row for row in read.rows[ref]}
            every = read.sites[ref]
            elsewhere = ", some outside this area" if every > len(sites) else ""
            for row in sites.values():
                kind = row["property_type"]
                rows.append(
                    _filled(
                        {
                            "manager": managers[ref],
                            "listed_as": row["name"],
                            "property_name": row["location_name"] or row["property_name"],
                            "address": row["address"],
                            "city": row["city"].title(),
                            "zip_code": row["zip_code"],
                            "county": row["county"].title(),
                            "units": _number(row["total_units"]) or None,
                            "units_are_for": (
                                f"All {every} sites of {row['property_name']} together{elsewhere}"
                                if every > 1
                                else None
                            ),
                            "property_type": kind if re.match("[A-Z][a-zA-Z]", kind) else None,
                            "year_built": _number(row["year_built"]) or None,
                            "owner_type": row["owner_type"],
                        }
                    )
                )
        return rows

    async def _new_york_rows(
        self,
        options: ManagerProperties,
        read: _Read,
        refs: list[str],
        managers: Mapping[str, str],
    ) -> list[Facts]:
        fields = (
            "registrationid buildingid boro housenumber streetname zip legalclassa legalclassb "
            "legalstories dobbuildingclass"
        ).split()
        ids = ", ".join(refs)

        async def terms() -> list[list[str]]:
            try:
                return await self._table(
                    NEW_YORK,
                    _REGISTRATIONS,
                    {
                        "registrationid": "registrationid",
                        "registrationenddate": "max(registrationenddate)",
                    },
                    f"where registrationid in ({ids}) group by registrationid",
                    read,
                )
            except UpstreamError:
                read.unread.append(
                    "registered_until could not be read now. Try the same call again."
                )
                return []

        buildings, ends = await asyncio.gather(
            self._table(
                NEW_YORK,
                _BUILDINGS,
                {name: name for name in fields},
                f"where {self._new_york_buildings(options)} and registrationid in ({ids}) "
                "order by legalclassa desc, buildingid",
                read,
            ),
            terms(),
        )
        until = {ref: day[:10] for ref, day in ends}
        places = {ref: number for number, ref in enumerate(refs)}
        rows: list[Facts] = []
        # The sort is stable, so the buildings of one registration stay largest first.
        for held in sorted(buildings, key=lambda row: places[row[0]]):
            row = dict(zip(fields, held, strict=True))
            ref = row["registrationid"]
            units, rooms = _number(row["legalclassa"]), _number(row["legalclassb"])
            rows.append(
                _filled(
                    {
                        "manager": managers[ref],
                        "address": f"{row['housenumber']} {row['streetname']}".strip(),
                        "borough": row["boro"].title(),
                        "zip_code": row["zip"],
                        "units": units if units or rooms else None,
                        "rooms": rooms or None,
                        "floors": _number(row["legalstories"]) or None,
                        "building_class": row["dobbuildingclass"].strip(),
                        "registered_until": until.get(ref),
                        "building_id": row["buildingid"],
                        "registration_id": ref,
                    }
                )
            )
        return rows

    async def _seattle_rows(
        self, options: ManagerProperties, read: _Read, managers: Mapping[str, str]
    ) -> list[Facts]:
        fields = (
            "permitnum propertyname rentalhousingunits originaladdress1 originalzip registereddate "
            "expiresdate propertycontactname link"
        ).split()
        table = await self._table(
            SEATTLE,
            _RENTALS,
            {name: name for name in fields},
            f"where {self._seattle_rentals(options)} "
            f"and propertycontactname in ({_quoted(sorted(managers))}) "
            f"order by rentalhousingunits desc, permitnum "
            f"limit {options.limit} offset {options.offset}",
            read,
            may_be_empty=options.offset > 0,
        )
        rows: list[Facts] = []
        for held in table:
            row = dict(zip(fields, held, strict=True))
            units = _number(row["rentalhousingunits"])
            contact = row["propertycontactname"]
            # A small rental is often named after its owner.
            named = units >= _FEWEST_UNITS_TO_NAME
            withheld = ["property_name"] if row["propertyname"] and not named else None
            link = re.search(r"https://services\.seattle\.gov/[^\s)]+", row["link"])
            rows.append(
                _filled(
                    {
                        "manager": managers.get(contact),
                        "listed_as": self._seattle_contact(contact)[0],
                        "property_name": row["propertyname"] if named else None,
                        "names_withheld": cast(JsonValue, withheld),
                        "address": row["originaladdress1"],
                        "city": "Seattle",
                        "zip_code": row["originalzip"],
                        "units": units or None,
                        "registered_on": row["registereddate"][:10],
                        "registered_until": row["expiresdate"][:10],
                        "registration_id": row["permitnum"],
                        "record_url": link[0] if link else None,
                    }
                )
            )
        return rows

    # ------------------------------------------------------------ what is returned

    @staticmethod
    def _left_out(read: _Read) -> Facts:
        reasons = {
            "private_person": "The register names a private person here.",
            "unclear_name": "The name does not show whether it is a person or a company.",
            "no_name": "The register names nobody here, or gives only a word such as Manager.",
            "agent_not_published": "The owner has another managing agent, whom the city does not "
            "publish.",
            "not_active": "The register no longer lists this licence as active.",
            "care_home_or_hospital": "A nursing home, assisted living home or hospital.",
            "registration_ran_out": "The registration is no longer valid, so the name may be old.",
            "not_finished": "The property is still being built.",
        }
        return {
            name: {**_published(_sum(read.left_out[name])), "reason": reason}
            for name, reason in reasons.items()
            if name in read.left_out
        }

    @staticmethod
    def _scope(options: _Where, read: _Read) -> tuple[str, Facts, datetime | None]:
        """What a count covers, in words and as facts, and the oldest date of its tables."""
        register = REGISTERS[options.registry]
        parts = [options.place, options.zip_code and f"ZIP code {options.zip_code}"]
        words = f"{register.name}{''.join(f', {part}' for part in parts if part)}"
        if options.licence:
            words += f", {options.licence} licences only"
        days = [day for day in read.updated.values() if isinstance(day, str)]
        facts: Facts = {
            "role": options.role,
            "register": register.name,
            "place": options.place,
            "zip_code": options.zip_code,
            "licence": options.licence,
        }
        return words, facts, datetime.fromisoformat(f"{min(days)}T00:00:00Z") if days else None

    def _organization(
        self, options: _Where, read: _Read, manager: _Manager, match: str = ""
    ) -> Primitive:
        name = manager.names[0][0]
        register = REGISTERS[options.registry]
        words, scope, updated = self._scope(options, read)
        count = manager.count
        units = "no published unit count"
        if count.counted:
            units = f"{count.units} units"
            units += f" at {count.counted} of them" if count.is_part else ""
        elif count.shared:
            units = "a unit count that cannot be split by place"
        return Organization(
            id=f"{self.provider_id}:{options.registry}:{manager.key.lower()}",
            provider=self.provider_id,
            title=name,
            name=name,
            industry="Property management" if options.role == "manager" else "Rental housing",
            url=register.page,
            updated_at=updated,
            summary=(
                f"{count.properties} properties with {units} in the {words}. This count is a floor "
                f"and not a company total. {register.roles[options.role].split('.')[0]}."
            ),
            attributes=_filled(scope)
            | _published(count)
            | {"count_is": "a floor"}
            | ({"match": match} if match else {}),
        )

    def _place(self, options: _Where, read: _Read, row: Facts) -> Primitive:
        locality = row.get("borough") or row.get("city")
        address = ", ".join(
            str(part) for part in (row.get("address"), locality, row.get("zip_code")) if part
        )
        name = str(row.get("property_name") or address)
        record = row.get("building_id") or row.get("registration_id") or address
        # The rows keep the key manager for both roles. Here an owner is never called one.
        named: Facts = {options.role: row.get("manager")}
        _, scope, updated = self._scope(options, read)
        keys = (
            "units units_are_for units_on_licence assisted_units rooms property_type state "
            "registered_until names_withheld"
        ).split()
        units, assisted, summary = row.get("units"), row.get("assisted_units"), None
        if several := row.get("units_are_for"):
            summary = f"{units} units. {several}."
        elif units and assisted:
            summary = f"{units} units in all, and {assisted} of them have rent help."
        return Place(
            id=f"{self.provider_id}:{options.registry}:{record}",
            provider=self.provider_id,
            title=name,
            name=name,
            address=address or None,
            place_type="rental property",
            url=str(row.get("record_url") or REGISTERS[options.registry].page),
            updated_at=updated,
            summary=summary,
            attributes={key: scope[key] for key in ("role", "register")}
            | _filled(named)
            | {key: row[key] for key in keys if key in row},
        )

    def _result(
        self,
        options: ManagerSearch | ManagerProperties,
        read: _Read,
        data: Facts,
        notes: list[str],
        primitives: list[Primitive],
        total: int,
    ) -> AdapterResult:
        register = REGISTERS[options.registry]
        after = options.offset + options.limit
        first = [_FLOOR_NOTE, register.units_mean] if register.units_mean else [_FLOOR_NOTE]
        owners = [_OWNER_NOTE] if options.role == "owner" else []
        shared = any(count.shared for count in read.counts.values())
        return AdapterResult(
            data={
                "register": register.name,
                "place": options.place,
                "zip_code": options.zip_code,
                **({"licence": options.licence} if options.licence else {}),
                "role": options.role,
                "role_means": register.roles[options.role],
                "counts_are": "a floor",
                **data,
                "covers": register.covers,
                "note": " ".join(
                    [*first, *owners, *notes, _MISSING_NOTE, *([_SHARED_NOTE] if shared else [])]
                ),
                "publisher_updated": read.updated,
            },
            source_urls=read.urls,
            primitives=primitives,
            page=Page(next_cursor=str(after) if after < total else None, total=total),
            partial=bool(read.unread),
            license=register.license,
            attribution=register.publisher,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [RentalManagersAdapter(http)]
