"""Company facts for sales research that need a search across a whole public register.

- ``fmcsa-fleets``: find US companies by the trucks and drivers they report to FMCSA, and read the
  operating authorities and insurance on file for one of them.
- ``open-data-finder``: find which registered city, county or state table holds a fact.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from itertools import product, zip_longest
from typing import Annotated, Literal, cast

import httpx
from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.company_names import (
    CANDIDATE_NOTE,
    MATCHES,
    WantedName,
    spellings,
    word_choices,
)
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    InvalidOptions,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
)
from pergamon.http import (
    HttpGateway,
    HttpResult,
    ensure_success,
    note_held,
    note_refused_key,
    note_unread,
    replaceable,
    settings_to_check,
)
from pergamon.primitives import Dataset, Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.lakehouse import (
    FMCSA_EQUIPMENT,
    FMCSA_EQUIPMENT_COLUMNS,
    FMCSA_FLEETS_PARQUET,
    fmcsa_fleets_hold_equipment,
    note_local_copy,
    query_fmcsa_fleets,
)
from pergamon.providers.nonapi import FLEET_MEASURES, POWER_UNITS_ONLY
from pergamon.providers.portals import Publisher, publishers
from pergamon.providers.table_query import (
    Filter,
    Scalar,
    duckdb_where,
    soda3_body,
    soql_order,
    soql_where,
)
from pergamon.providers.utils import as_list, as_object, optional_int
from pergamon.ranking import REQUEST_VERBS, STOPWORDS

# The register has millions of rows and version 3 can take minutes on a new question.
_FLEET_TIMEOUT_SECONDS = 240.0
_KEEP_FINISHED_SECONDS = 900.0
_MAX_RUNNING = 6
_TOKEN_HELP = "https://dev.socrata.com/docs/app-tokens"
_MONTHLY_TIMEOUT_SECONDS = 40.0
# One read with all its retries.
_MONTHLY_READ_SECONDS = 45.0
_LAST_ROW_SECONDS = 8.0
_LAST_ROW_DAYS = 75
# The monthly table is loaded about two weeks after its last row and then stays for a month.
_MONTHLY_LAG_DAYS = 45
_NARROW = (
    "The same search is often faster the second time, so ask again. Or add a state or a city, "
    "or leave out include_total"
)

# Readable cargo names for the register's flag columns.
_CARGO = {
    "general_freight": "crgo_genfreight",
    "household_goods": "crgo_household",
    "metal": "crgo_metalsheet",
    "motor_vehicles": "crgo_motoveh",
    "logs_lumber": "crgo_logpole",
    "building_materials": "crgo_bldgmat",
    "machinery": "crgo_machlrg",
    "fresh_produce": "crgo_produce",
    "liquids_gases": "crgo_liqgas",
    "intermodal_containers": "crgo_intermodal",
    "passengers": "crgo_passengers",
    "oilfield_equipment": "crgo_oilfield",
    "livestock": "crgo_livestock",
    "grain_feed_hay": "crgo_grainfeed",
    "coal": "crgo_coalcoke",
    "meat": "crgo_meat",
    "garbage": "crgo_garbage",
    "us_mail": "crgo_usmail",
    "chemicals": "crgo_chem",
    "dry_bulk": "crgo_drybulk",
    "refrigerated_food": "crgo_coldfood",
    "beverages": "crgo_beverages",
    "paper": "crgo_paperprod",
    "utilities": "crgo_utility",
    "farm_supplies": "crgo_farmsupp",
    "construction": "crgo_construct",
    "water_well": "crgo_waterwell",
}
Cargo = Literal[
    "general_freight",
    "household_goods",
    "metal",
    "motor_vehicles",
    "logs_lumber",
    "building_materials",
    "machinery",
    "fresh_produce",
    "liquids_gases",
    "intermodal_containers",
    "passengers",
    "oilfield_equipment",
    "livestock",
    "grain_feed_hay",
    "coal",
    "meat",
    "garbage",
    "us_mail",
    "chemicals",
    "dry_bulk",
    "refrigerated_food",
    "beverages",
    "paper",
    "utilities",
    "farm_supplies",
    "construction",
    "water_well",
]

# FMCSA's published authority types.
_AUTHORITY = {
    "household_goods": "Motor Carrier of Household Goods",
    "property": "Motor Carrier of Property (Except Household Goods)",
    "passengers": "Motor Carrier of Passengers",
    "household_goods_broker": "Broker of Household Goods",
    "property_broker": "Broker of Property (Except Household Goods)",
    "household_goods_forwarder": "Freight Forwarder of Household Goods",
    "property_forwarder": "Freight Forwarder of Property (Except Household Goods)",
    "household_goods_enterprise": "Enterprise Motor Carrier of Household Goods",
    "property_enterprise": "Enterprise Motor Carrier of Property (Except Household Goods)",
    "mexico_household_goods": "Mexico Domiciled Motor Carrier of Household Goods",
    "mexico_property": "Mexico Domiciled Motor Carrier of Property (Except Household Goods)",
    "mexico_private_property": (
        "Mexico Domiciled Private Motor Carrier of Property (Except Household Goods)"
    ),
    "emergency_temporary": "Emergency Temporary Authority",
}
Authority = Literal[
    "household_goods",
    "property",
    "passengers",
    "household_goods_broker",
    "property_broker",
    "household_goods_forwarder",
    "property_forwarder",
    "household_goods_enterprise",
    "property_enterprise",
    "mexico_household_goods",
    "mexico_property",
    "mexico_private_property",
    "emergency_temporary",
]
_AREA = {"A": "interstate", "B": "in-state only, hazmat", "C": "in-state only"}
_MILES_SOURCE = {"1": "company filing", "2": "safety audit", "3": "investigation"}
# Yes or no columns of the monthly table that say how a company operates.
_OPERATION = {
    "authorized_for_hire": "authorized for hire",
    "exempt_for_hire": "exempt for hire",
    "private_property": "private property",
    "private_passenger_business": "private passenger, business",
    "private_passenger_nonbusiness": "private passenger, non-business",
    "migrant": "migrant",
    "us_mail": "US mail",
    "federal_government": "federal government",
    "state_government": "state government",
    "local_government": "local government",
    "indian_tribe": "Indian tribe",
}
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_COVER = {"1": "liability", "2": "cargo", "3": "bond", "4": "trust fund"}
_USDOT_STATUS = {"A": "active", "I": "inactive", "P": "pending"}
_IMPORT_FLEETS = "pergamon lakehouse import fmcsa-fleets --file FILE.csv --store DIR"
_IMPORT_AGAIN = (
    "This local copy has no counts by kind of vehicle. Download the full file again and run "
    f"{_IMPORT_FLEETS}"
)
_ONE_COMPANY = "fmcsa-safer:carriers.get"
_CANCELLED = "liability cancellation notice"
# Companies write the same city in different ways.
_CITY_WORDS = (
    ("ST", "ST.", "SAINT"),
    ("STE", "STE.", "SAINTE"),
    ("FT", "FT.", "FORT"),
    ("MT", "MT.", "MOUNT"),
    ("N", "N.", "NO", "NORTH"),
    ("S", "S.", "SO", "SOUTH"),
    ("E", "E.", "EAST"),
    ("W", "W.", "WEST"),
)


_NAME_COLUMNS = ("legal_name", "dba_name")
_MOVER_WORDS = ("MOVING", "MOVERS", "VAN LINE", "RELOCATION")
# The rules of _count_warning in the monthly table's own terms.
_DOUBTFUL = (
    "nbr_power_unit::number>150000 OR nbr_power_unit::number between 99990 and 100010 "
    "OR driver_total::number>150000 OR driver_total::number between 99990 and 100010 "
    "OR (driver_total::number>=10000 AND driver_total::number>100*nbr_power_unit::number) "
    "OR (nbr_power_unit::number>=30 AND nbr_power_unit::number>10*driver_total::number)"
)


class CarrierSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the legal or DBA name, such as plumbing or a company name. Parts of words "
            "match too, so roofing also finds waterproofing. Bros finds Brothers."
        ),
    )
    any_name: list[Annotated[str, Field(min_length=3, max_length=60)]] | None = Field(
        default=None,
        min_length=1,
        max_length=8,
        description=(
            "Companies with any of these in the legal or DBA name, for a trade that has several "
            'words, such as ["septic", "drain"].'
        ),
    )
    dba_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the doing-business-as (DBA) name.",
    )
    state: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description="City as filed. St, St. and Saint find each other, and so do Ft and Fort.",
    )
    zip_prefix: str | None = Field(default=None, pattern=r"^\d{3,5}$")
    min_trucks: int | None = Field(
        default=None,
        ge=0,
        le=1_000_000,
        description=(
            "Fewest power units. These are trucks, truck tractors, buses, vans and limousines "
            "together, owned and leased. It does not prove a number of trucks or of owned "
            "trucks. min_owned_straight_trucks does."
        ),
    )
    max_trucks: int | None = Field(
        default=None, ge=0, le=1_000_000, description="Most power units, counted as in min_trucks."
    )
    min_owned_straight_trucks: int | None = Field(
        default=None,
        le=1_000_000,
        description=(
            "Fewest straight trucks the company says it owns, such as box trucks and cargo vans, "
            "without tractors or leased trucks. For over 20 set 21. Companies that left "
            "this count blank are missing. Only in FMCSA's full register, which refuses most "
            "requests without a token, or in a local copy."
        ),
    )
    max_owned_straight_trucks: int | None = Field(
        default=None,
        le=1_000_000,
        description=(
            "Most straight trucks the company says it owns. Companies that left the count blank "
            "are missing, so this cannot find companies that own none."
        ),
    )
    min_drivers: int | None = Field(
        default=None,
        ge=0,
        le=1_000_000,
        description=(
            "Set this with min_trucks to skip most companies that mistyped their vehicles."
        ),
    )
    cargo: Cargo | None = Field(
        default=None,
        description=(
            "Freight the company says it hauls. Only FMCSA's full register has it, and that "
            "refuses most requests without a token. For movers use authority."
        ),
    )
    hazmat: bool | None = None
    registered_since: date | None = Field(
        default=None, description="Only companies added to the register on or after this date."
    )
    updated_since: date | None = Field(
        default=None, description="Only fleet counts the company filed on or after this date."
    )
    active_only: bool = Field(
        default=True,
        description=(
            "Set false to add companies whose USDOT number is inactive, from the full register, "
            "which refuses most requests without a token. For movers that lost their authority "
            "use authority and authority_status=inactive, which need none."
        ),
    )
    movers: bool = Field(
        default=False,
        description=(
            "Moving companies of a place in one list. Holders of federal household goods "
            "authority, and companies that work in-state only and are named like a mover. Needs a "
            "state, city or ZIP. mover_evidence says why each one is listed."
        ),
    )
    authority: Authority | None = Field(
        default=None,
        description=(
            "Federal operating authority the company holds, such as household_goods for movers. "
            "Add a state or a city. Without one a property search can take 45 seconds or fail."
        ),
    )
    authority_status: Literal["active", "inactive", "pending", "withdrawn"] | None = Field(
        default=None,
        description="Status of that authority. Means active when only authority is set.",
    )
    interstate: bool | None = Field(
        default=None,
        description="True for companies that cross state lines. False for in-state only.",
    )
    private_fleet: bool | None = Field(
        default=None,
        description="True for companies that only haul their own goods or people, not for hire.",
    )
    monthly_table: bool = Field(
        default=False,
        description=(
            "Read FMCSA's monthly table even with a token or a local copy. It needs no token but "
            "can be a month behind, and has no cargo and no inactive companies."
        ),
    )
    include_total: bool = Field(
        default=False,
        description=(
            "Count every match with an extra, slower query. In the monthly table this also adds up "
            "the power units and counts the separate companies, as in a franchise."
        ),
    )
    sort_by_trucks: bool = Field(
        default=False,
        description=(
            "Most power units first. In the monthly table, counts that look like typing errors "
            "come last."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=100_000)

    @model_validator(mode="after")
    def check_scope(self) -> CarrierSearch:
        if not any(
            (
                self.name,
                self.any_name,
                self.dba_name,
                self.state,
                self.city,
                self.zip_prefix,
                self.min_trucks,
                self.min_owned_straight_trucks,
                self.authority,
            )
        ):
            raise ValueError(
                "Narrow the search with a name, any_name, dba_name, state, city, ZIP, min_trucks, "
                "min_owned_straight_trucks or authority"
            )
        if self.movers:
            if not (self.state or self.city or self.zip_prefix):
                raise ValueError("movers needs a state, city or zip_prefix")
            if self.authority or self.authority_status or self.interstate is not None:
                raise ValueError(
                    "movers already reads the authority and the operating area. Leave out "
                    "authority, authority_status and interstate"
                )
        if (
            self.min_trucks is not None
            and self.max_trucks is not None
            and self.min_trucks > self.max_trucks
        ):
            raise ValueError("min_trucks is larger than max_trucks")
        least, most = self.min_owned_straight_trucks, self.max_owned_straight_trucks
        if any(bound is not None and bound < 1 for bound in (least, most)):
            raise ValueError(
                "The register leaves owned straight trucks blank and does not write 0, and a "
                "blank can also mean that the company did not say. So it cannot find companies "
                "that own none. Start at 1"
            )
        if least is not None and most is not None and least > most:
            raise ValueError("min_owned_straight_trucks is larger than max_owned_straight_trucks")
        if self.needs_monthly and self.needs_full:
            raise ValueError(
                f"{self.needs_full} is only in FMCSA's full register. movers, authority, "
                "authority_status, interstate, private_fleet and monthly_table read the monthly "
                "table. Search for one or the other. For movers use authority=household_goods "
                "without cargo"
            )
        return self

    @property
    def needs_full(self) -> str | None:
        """The option that only the full register can answer."""
        if self.cargo:
            return "cargo"
        if self.min_owned_straight_trucks is not None:
            return "min_owned_straight_trucks"
        if self.max_owned_straight_trucks is not None:
            return "max_owned_straight_trucks"
        return None if self.active_only else "active_only=false"

    @property
    def asks_owned(self) -> bool:
        bounds = (self.min_owned_straight_trucks, self.max_owned_straight_trucks)
        return any(bound is not None for bound in bounds)

    @property
    def needs_monthly(self) -> bool:
        asked = (self.authority, self.authority_status, self.interstate, self.private_fleet)
        return self.monthly_table or self.movers or any(value is not None for value in asked)

    def filters(self) -> list[Filter]:
        out: list[Filter] = []

        def add(column: str, op: str, value: str | int | list[str]) -> None:
            out.append(Filter.model_validate({"column": column, "op": op, "value": value}))

        if self.active_only:
            add("status_code", "eq", "A")
        if self.state:
            add("phy_state", "eq", self.state.upper())
        if self.city:
            cities = _cities(self.city)
            add("phy_city", "in" if cities[1:] else "eq", cities if cities[1:] else cities[0])
        if self.zip_prefix:
            add("phy_zip", "starts_with", self.zip_prefix)
        for word in (self.dba_name or "").split():
            add("dba_name", "contains", word)
        if self.min_trucks is not None:
            add("power_units", "gte", self.min_trucks)
        if self.max_trucks is not None:
            add("power_units", "lte", self.max_trucks)
        # A comparison leaves out blank cells, so a company that filed nothing never matches.
        owned = FMCSA_EQUIPMENT["straight_trucks"]["owned"]
        if self.min_owned_straight_trucks is not None:
            add(owned, "gte", self.min_owned_straight_trucks)
        if self.max_owned_straight_trucks is not None:
            add(owned, "lte", self.max_owned_straight_trucks)
        if self.min_drivers is not None:
            add("total_drivers", "gte", self.min_drivers)
        if self.cargo:
            add(_CARGO[self.cargo], "eq", "X")
        if self.hazmat is not None:
            add("hm_ind", "eq", "Y" if self.hazmat else "N")
        # The register stores dates as YYYYMMDD text, which sorts in date order.
        if self.registered_since:
            add("add_date", "gte", self.registered_since.strftime("%Y%m%d"))
        if self.updated_since:
            add("mcs150_date", "gte", self.updated_since.strftime("%Y%m%d"))
        return out

    def build_soql_where(self) -> str:
        parts: list[str] = []
        base = soql_where(self.filters())
        if base:
            parts.append(base)
        for words in word_choices(self.name or ""):
            either = [
                f"contains(upper(`{column}`),'{word}')"
                for word in (word.replace("'", "''") for word in words)
                for column in ("legal_name", "dba_name")
            ]
            parts.append(f"({' OR '.join(either)})")
        if self.any_name:
            text = [name.upper().replace("'", "''") for name in self.any_name]
            either = [
                f"contains(upper(`{column}`),'{name}')"
                for name in text
                for column in ("legal_name", "dba_name")
            ]
            parts.append(f"({' OR '.join(either)})")
        return " AND ".join(parts)

    def build_duckdb_where(self) -> tuple[str, list[Scalar]]:
        condition, bound = duckdb_where(self.filters())
        parts = [condition] if condition else []
        one = '(contains(upper("legal_name"), upper(?)) OR contains(upper("dba_name"), upper(?)))'
        for words in [*word_choices(self.name or ""), *([self.any_name] if self.any_name else [])]:
            parts.append(f"({' OR '.join([one] * len(words))})")
            bound.extend(word for word in words for _ in range(2))
        return " AND ".join(parts), bound

    def build_monthly_where(self) -> str:
        """The same search in the monthly table's own columns, where every cell is text."""
        out: list[Filter] = []

        def add(column: str, op: str, value: str | int | list[str]) -> None:
            out.append(Filter.model_validate({"column": column, "op": op, "value": value}))

        if self.state:
            add("phy_state", "eq", self.state.upper())
        if self.city:
            cities = _cities(self.city)
            add("phy_city", "in" if cities[1:] else "eq", cities if cities[1:] else cities[0])
        if self.zip_prefix:
            add("phy_zip", "starts_with", self.zip_prefix)
        if self.min_trucks is not None:
            add("nbr_power_unit", "gte", self.min_trucks)
        if self.max_trucks is not None:
            add("nbr_power_unit", "lte", self.max_trucks)
        if self.min_drivers is not None:
            add("driver_total", "gte", self.min_drivers)
        if self.hazmat is not None:
            add("hm_flag", "eq", "true" if self.hazmat else "false")
        if self.interstate is not None:
            add("carrier_operation", "in", ["A"] if self.interstate else ["B", "C"])
        if self.private_fleet is not None:
            add("private_only", "eq", "true" if self.private_fleet else "false")
        parts = [soql_where(out)] if out else []
        # Names are all capitals. LIKE takes half the time of contains(upper()) on this table.
        for word in (self.dba_name or "").split():
            parts.append(f"dba_name like {_like(word)}")
        parts += [_named(words) for words in word_choices(self.name or "")]
        if self.any_name:
            parts.append(_named(self.any_name))
        if self.registered_since:
            parts.append(_since("add_date", self.registered_since))
        if self.updated_since:
            parts.append(_since("mcs150_date", self.updated_since))
        return " AND ".join(parts)

    def monthly_order(self) -> list[str]:
        """The company with exactly this name first, then the largest fleets."""
        out = []
        if wanted := self.name or self.dba_name:
            exact = "'" + wanted.upper().replace("'", "''") + "'"
            out.append(f"case(dba_name={exact} OR legal_name={exact},0,true,1)")
        if self.sort_by_trucks:
            out.append(f"case({_DOUBTFUL},1,true,0)")
            out.append(soql_order("nbr_power_unit", True, True))
        return out

    def build_authority_where(self) -> str:
        if self.authority is None and self.authority_status is None:
            return ""
        status = (self.authority_status or "active").title()
        kind = f"op_auth_type='{_AUTHORITY[self.authority]}' AND " if self.authority else ""
        return f"{kind}op_auth_status='{status}'"


class CarrierAuthority(
    BaseModel, extra="forbid", str_strip_whitespace=True, coerce_numbers_to_str=True
):
    usdot_number: str = Field(
        pattern=r"^0*[1-9]\d{0,7}$", description="The carrier's USDOT number, such as 264184."
    )


def _cities(city: str) -> list[str]:
    """How companies file one city, such as ST LOUIS, ST. LOUIS and SAINT LOUIS."""
    choices = []
    for word in re.findall(r"[^\s-]+", city.upper().replace(".", ". ")):
        same = next((group for group in _CITY_WORDS if word in group), (word,))
        if "'" in word:
            # The monthly table holds two apostrophes, as in O''FALLON.
            same = tuple(word.replace("'", mark) for mark in ("'", "''", "", " "))
        choices.append(same)
    names = [city.upper()]
    if choices:
        for gap in (" ", "  ", "-", " - ", ""):
            names += [gap.join(words) for words in product(*choices)]
    return list(dict.fromkeys(names))[:100]


def _like(word: str) -> str:
    # A wildcard typed by the caller matches any one character, itself included.
    return "'%" + re.sub(r"[%_\\]", "_", word.upper()).replace("'", "''") + "%'"


def _named(names: Iterable[str]) -> str:
    either = [f"{column} like {_like(name)}" for name in names for column in _NAME_COLUMNS]
    return f"({' OR '.join(either)})"


def _says_mover(facts: dict[str, JsonValue]) -> bool:
    return any(
        word in str(facts.get(column) or "") for word in _MOVER_WORDS for column in _NAME_COLUMNS
    )


def _since(column: str, day: date) -> str:
    """On or after a day, for dates written as 05-NOV-26, which do not sort as text."""
    today = datetime.now(UTC).date()
    day = max(day, date(today.year - 70, 1, 1))
    first, *later = [f"'{m}-{day:%y}'" for m in _MONTHS[day.month - 1 :]]
    years = [f"'{year % 100:02d}'" for year in range(day.year + 1, today.year + 1)]
    parts = [f"(substring({column},4,6)={first} AND substring({column},1,2)>='{day:%d}')"]
    if later:
        parts.append(f"substring({column},4,6) in({','.join(later)})")
    if years:
        parts.append(f"substring({column},8,2) in({','.join(years)})")
    return f"({' OR '.join(parts)})"


def _written_day(value: JsonValue) -> str | None:
    """Turn 05-NOV-26 into 2026-11-05. A year after this one belongs to the last century."""
    match = re.fullmatch(r"(\d\d)-([A-Z]{3})-(\d\d)", str(value))
    if not match or match[2] not in _MONTHS:
        return None
    year = 2000 + int(match[3])
    if year > datetime.now(UTC).year:
        year -= 100
    return f"{year}-{_MONTHS.index(match[2]) + 1:02d}-{match[1]}"


def _dollars(value: JsonValue) -> int | None:
    try:
        return round(float(str(value)))
    except (ValueError, OverflowError):
        return None


def _yes(value: JsonValue) -> bool | None:
    return {"true": True, "false": False}.get(str(value).casefold())


def _place(row: dict[str, JsonValue], street: str, *rest: str) -> str | None:
    place = " ".join(p for key in rest if (p := _word(row.get(key))))
    return ", ".join(p for p in (_word(row.get(street)), place) if p).replace("''", "'") or None


def _record_url(dot: str) -> str:
    return (
        "https://safer.fmcsa.dot.gov/query.asp?searchtype=ANY&query_type="
        f"queryCarrierSnapshot&query_param=USDOT&query_string={dot}"
    )


def _day(value: JsonValue) -> str | None:
    match = re.match(r"(\d{4})(\d{2})(\d{2})", value) if isinstance(value, str) else None
    return "-".join(match.groups()) if match else None


def _count(value: JsonValue) -> int | None:
    if isinstance(value, str):
        return int(value) if re.fullmatch(r"\s*[0-9]+\s*", value) else None
    return optional_int(value)


def _filler(count: int | None, what: str) -> str | None:
    # The largest real fleets file about 138,000 power units and 129,000 drivers.
    if count and (count > 150_000 or 99_990 <= count <= 100_010):
        return (
            f"{count:,} {what} looks like a filler or typing error. Do not quote the count "
            "without checking"
        )
    return None


def _count_warning(trucks: int | None, drivers: int | None) -> str | None:
    """Flag counts such as 100,001 power units and 4 drivers, which small companies do file."""
    if found := _filler(trucks, "power units") or _filler(drivers, "drivers"):
        return found
    if trucks is None or drivers is None:
        return None
    if drivers >= 10_000 and drivers > 100 * max(trucks, 1):
        return (
            f"{drivers:,} drivers against {trucks:,} power units. Likely a filing error. Do "
            "not quote either count without checking"
        )
    if trucks < 30 or trucks <= 10 * max(drivers, 1):
        return None
    return (
        f"{trucks:,} power units for {drivers:,} drivers. Likely a filing error, unless the "
        "company rents out vehicles. Do not quote the count without checking"
    )


def _equipment(row: dict[str, JsonValue]) -> dict[str, dict[str, int | None]]:
    """The count of each kind of vehicle, by how the company holds it. Blank cells stay null."""
    return {
        kind: {way: _count(row.get(column)) for way, column in ways.items()}
        for kind, ways in FMCSA_EQUIPMENT.items()
    }


def _filed(*kinds: dict[str, int | None]) -> int | None:
    """What was filed for these kinds, added up. Null when every cell was blank."""
    counts = [count for kind in kinds for count in kind.values() if count is not None]
    return sum(counts) if counts else None


def _equipment_warning(
    equipment: dict[str, dict[str, int | None]], total_trucks: int | None
) -> str | None:
    """Flag typing errors in one kind of vehicle, and kinds that exceed the total of trucks."""
    for kind, ways in equipment.items():
        for way, count in ways.items():
            if found := _filler(count, f"{way} {kind}".replace("_", " ")):
                return found
    trucks = _filed(equipment["straight_trucks"], equipment["truck_tractors"])
    if trucks is None or total_trucks is None or trucks <= total_trucks:
        return None
    return (
        f"The straight trucks and truck tractors add up to {trucks:,}, more than the total of "
        f"{total_trucks:,} trucks, which appears to include both. Do not quote either count "
        "without checking"
    )


def _last_years() -> str:
    """This year and the two before it, as the monthly table writes them."""
    year = datetime.now(UTC).year
    return ",".join(f"'{(year - back) % 100:02d}'" for back in range(3))


def _sums(row: dict[str, JsonValue]) -> dict[str, int]:
    """What the publisher added up over every match, not only this page.

    trucks_total and their_trucks are the first names of two sums of power units. They stay for
    callers that read them.
    """
    names = {
        "names": "separate_legal_names",
        "trucks": "trucks_total",
        "doubtful": "doubtful_counts_left_out",
        "old": "counts_filed_over_two_years_ago",
    }
    found = {label: _count(row.get(name)) for name, label in names.items()}
    held = {label: number for label, number in found.items() if number is not None}
    if len(held) < len(names):
        return {}
    held["power_units_total"] = held["trucks_total"]
    phrase, trucks = _count(row.get("phrase")), _count(row.get("phrase_trucks"))
    if phrase is not None and trucks is not None:
        held |= {
            "companies_with_the_whole_name": phrase,
            "their_trucks": trucks,
            "their_power_units": trucks,
        }
    return held


def _object(value: JsonValue) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}


def _loaded(response: HttpResult) -> str | None:
    """The day the publisher last loaded the table that answered."""
    try:
        return parsedate_to_datetime(response.header("last-modified") or "").date().isoformat()
    except ValueError:
        return None


def _wait_seconds(exc: UpstreamError) -> int | None:
    """The wait the portal asked for, if it asked for one."""
    return _count((exc.headers or {}).get("Retry-After")) or None


def _word(value: JsonValue) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _full_facts(row: dict[str, JsonValue], *, split: bool = True) -> dict[str, JsonValue]:
    """One row of the full register or of a local copy of it.

    ``split`` is false for a local copy from before the counts by kind of vehicle were kept.
    """
    dot = str(row.get("dot_number") or "")
    units = _count(row.get("power_units"))
    drivers = _count(row.get("total_drivers"))
    status = _USDOT_STATUS.get(str(row.get("status_code")))
    # TRUCK_UNITS seems to count tractors too, because far more companies fill it than file a
    # straight truck. FMCSA's dictionary only says total number of trucks.
    total_trucks = _count(row.get("truck_units"))
    equipment = _equipment(row) if split else None
    warning = _count_warning(units, drivers)
    if equipment is None:
        note = _IMPORT_AGAIN
    else:
        warning = warning or _equipment_warning(equipment, total_trucks)
        note = (
            "Null in equipment means that the company left it blank. It does not mean zero. "
            "straight_trucks adds up only what was filed. "
            if _filed(*equipment.values()) is not None
            else "The public file holds no count by kind of vehicle for this company, so its "
            "straight trucks and what it owns are unknown. The file leaves out hazmat tank "
            "trucks, which the form counts apart. "
        ) + "total_trucks appears to include truck tractors. FMCSA does not say so."
    facts: dict[str, JsonValue] = {
        "legal_name": _word(row.get("legal_name")),
        "dba_name": _word(row.get("dba_name")),
        "usdot_number": dot,
        "address": _place(row, "phy_street", "phy_city", "phy_state", "phy_zip"),
        "phone": _word(row.get("phone")),
        "power_units": units,
        "count_warning": warning,
        "total_trucks": total_trucks,
        "straight_trucks": _filed(equipment["straight_trucks"]) if equipment else None,
        "buses": _count(row.get("bus_units")),
        "equipment": cast(JsonValue, equipment),
        "counts_note": note,
        "drivers": drivers,
        "cdl_drivers": _count(row.get("total_cdl")),
        "operation": _word(row.get("classdef")),
        "hazmat": {"Y": True, "N": False}.get(str(row.get("hm_ind"))),
        "organization_type": _word(row.get("business_org_desc")),
        "safety_rating": _word(row.get("safety_rating")),
        "annual_miles": _count(row.get("mcs150_mileage")),
        "annual_miles_year": _word(row.get("mcs150_mileage_year")),
        "registered": _day(row.get("add_date")),
        "counts_filed": _day(row.get("mcs150_date")),
        "active": status == "active" if status else None,
        "usdot_status": status,
        "company_officer_1": _word(row.get("company_officer_1")),
        "company_officer_2": _word(row.get("company_officer_2")),
        "record_url": _record_url(dot),
    }
    if equipment is None:
        facts["measures_not_given"] = ["straight_trucks", "equipment"]
    return facts


def _miles(row: dict[str, JsonValue], miles: str, year: str) -> tuple[int | None, str | None]:
    """Year 0 means nothing was filed. Some companies typed the miles into the year."""
    when = _count(row.get(year))
    if not when:
        return None, None
    return _count(row.get(miles)), str(when) if 1970 <= when <= datetime.now(UTC).year else None


def _monthly_facts(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """One row of the monthly table. Fields it does not publish are left out, not blank."""
    dot = str(row.get("dot_number") or "")
    units = _count(row.get("nbr_power_unit"))
    drivers = _count(row.get("driver_total"))
    miles, miles_year = _miles(row, "mcs150_mileage", "mcs150_mileage_year")
    recent, recent_year = _miles(row, "recent_mileage", "recent_mileage_year")
    how = [label for key, label in _OPERATION.items() if _yes(row.get(key))]
    other = _word(row.get("op_other"))
    return {
        "legal_name": _word(row.get("legal_name")),
        "dba_name": _word(row.get("dba_name")),
        "usdot_number": dot,
        "address": _place(row, "phy_street", "phy_city", "phy_state", "phy_zip"),
        "country": _word(row.get("phy_country")),
        "mailing_address": _place(
            row, "mailing_street", "mailing_city", "mailing_state", "mailing_zip"
        ),
        "phone": _word(row.get("telephone")),
        "fax": _word(row.get("fax")),
        "email_filed_by_company": _word(row.get("email_address")),
        "power_units": units,
        "count_warning": _count_warning(units, drivers),
        "counts_note": POWER_UNITS_ONLY,
        "measures_not_given": list(FLEET_MEASURES),
        "drivers": drivers,
        "operating_area": _AREA.get(str(row.get("carrier_operation"))),
        "private_fleet": _yes(row.get("private_only")),
        "operation": "; ".join([*how, *([other] if other and other != "N" else [])]) or None,
        "hazmat": _yes(row.get("hm_flag")),
        "passenger_carrier": _yes(row.get("pc_flag")),
        "annual_miles": miles,
        "annual_miles_year": miles_year,
        "recent_miles": recent,
        "recent_miles_year": recent_year,
        "recent_miles_source": _MILES_SOURCE.get(str(row.get("vmt_source_id"))),
        "registered": _written_day(row.get("add_date")),
        "counts_filed": _written_day(row.get("mcs150_date")),
        "active": True,
        "record_url": _record_url(dot),
    }


def _authority_facts(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """FMCSA's dictionary says thousands, but the table holds whole dollars."""
    return {
        "type": _word(row.get("op_auth_type")),
        "status": _word(row.get("op_auth_status")),
        "docket_number": _word(row.get("docket_number")),
        "insurance_required_usd": _dollars(row.get("min_cov_amount")),
        "insurance_on_file_usd": _dollars(row.get("bipd_file")),
        "cargo_insurance_required": _yes(row.get("cargo_req")),
        "cargo_insurance_on_file": _yes(row.get("cargo_file")),
        "bond_required": _yes(row.get("bond_req")),
        "bond_on_file": _yes(row.get("bond_file")),
    }


def _policy_facts(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    form = _word(row.get("ins_form_code"))
    code = str(row.get("ins_type_code") or "")
    return {
        # Insurers use form BMC-35 to say that cover ends.
        "kind": _CANCELLED if form == "BMC-35" else _COVER.get(code, code or None),
        "insurer": _word(row.get("insurance_company_name")),
        "limit_usd": _dollars(row.get("max_cov_amount")) or None,
        "above_usd": _dollars(row.get("underl_lim_amount")) or None,
        "layer": {"P": "primary", "E": "excess"}.get(str(row.get("ins_class_code"))),
        "effective": _day(row.get("effective_date")),
        "received": _day(row.get("trans_date")),
        "policy_number": _word(row.get("policy_no")),
        "form": form,
        "docket_number": _word(row.get("docket_number")),
    }


def _ending(policies: list[JsonValue], *, insured: bool) -> list[str]:
    """Say when cover ended or will end, from the insurers' cancellation notices."""
    notices = [p for policy in policies if (p := as_object(policy))["kind"] == _CANCELLED]
    if not notices:
        return []
    last = max(str(p["effective"] or "") for p in notices)
    if not last:
        return ["An insurer filed a cancellation notice without a readable date."]
    ended = last <= datetime.now(UTC).date().isoformat()
    if insured:
        return [
            f"An insurer's cancellation notice {'ended' if ended else 'will end'} one policy on "
            f"{last}. A liability filing is also on file. Compare the dates in insurance."
        ]
    return [
        f"{'Cover ended' if ended else 'Cover ends'} on {last}, by the insurer's cancellation "
        "notice. No other liability filing is on file."
    ]


class FmcsaCensusAdapter(SourceAdapter):
    provider_id = "fmcsa-fleets"
    host = "data.transportation.gov"
    dataset = "az4n-8mr2"
    # These three answer without a token.
    monthly = "kjg3-diqy"
    authorities = "b7hi-urve"
    policies = "6w58-hmdi"
    # Keep email_address strictly excluded from projections of the full register.
    _FIELDS = (
        "dot_number,legal_name,dba_name,phy_street,phy_city,phy_state,phy_zip,phone,"
        "truck_units,power_units,bus_units,total_drivers,total_cdl,classdef,hm_ind,"
        "business_org_desc,safety_rating,add_date,mcs150_date,mcs150_mileage,"
        "mcs150_mileage_year,status_code,company_officer_1,company_officer_2,"
        + ",".join(FMCSA_EQUIPMENT_COLUMNS)
    )

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._token = settings.socrata_app_token
        self._store = settings.lakehouse_dir
        self._wait = settings.slow_search_wait_seconds
        self._searches: dict[str, tuple[float, asyncio.Task[tuple[datetime, AdapterResult]]]] = {}
        self._last_row: tuple[datetime, str] | None = None
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"carriers.search", "carriers.authority"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="FMCSA Fleet Register",
            description=(
                "Find US companies by vehicle and driver counts, state, city, operating "
                "authority, cargo and registration date. Covers movers, haulers and businesses "
                "that run their own trucks. Shows the authorities and insurance on file for one "
                "carrier."
            ),
            homepage=f"https://{self.host}/d/{self.dataset}",
            license="U.S. Government public data; fleet counts are reported by each company",
            attribution="Federal Motor Carrier Safety Administration (FMCSA)",
            capabilities=(
                CapabilityDescriptor(
                    id="carriers.search",
                    summary=(
                        "Which movers, haulers or private fleets in a state run 5 to 20 trucks? "
                        "Find companies by trucks, drivers, place and operating authority, with "
                        "address, phone and the email they filed. The count is power units, which "
                        "includes buses and leased trucks. The full register also counts straight "
                        "trucks, tractors and buses apart, owned or leased."
                    ),
                    input_model=CarrierSearch,
                ),
                CapabilityDescriptor(
                    id="carriers.authority",
                    summary=(
                        "Is this carrier licensed and insured? Read every operating authority "
                        "and insurance policy on file for one USDOT number."
                    ),
                    input_model=CarrierAuthority,
                ),
            ),
        )

    async def _read(self, params: dict[str, str | int], *, owned: bool = False) -> HttpResult:
        """Rows of the full register. With ``owned`` the search asks for owned straight trucks,
        which SAFER does not show, so no error may send the caller there."""
        look_up = "" if owned else f", or look up one company with {_ONE_COMPANY}"
        instead: dict[str, JsonValue] = (
            {"other_sources": ["company-site:claims.read"]}
            if owned
            else {"one_company": _ONE_COMPANY}
        )
        # The register refuses the older address even with a token.
        if self._token:
            try:
                response = await self._http.post_json(
                    f"https://{self.host}/api/v3/views/{self.dataset}/query.json",
                    json_body=soda3_body(params),
                    headers={"X-App-Token": self._token},
                    allowed_hosts=(self.host,),
                    timeout_seconds=_FLEET_TIMEOUT_SECONDS,
                )
            except UpstreamError as exc:
                if not isinstance(exc.__cause__, httpx.TimeoutException):
                    raise
                raise UpstreamError(
                    f"FMCSA did not answer within {_FLEET_TIMEOUT_SECONDS:.0f} seconds. Its "
                    "register is large. Import the file once with pergamon lakehouse for fast "
                    f"searches{look_up}"
                ) from exc
        else:
            response = await self._http.get(
                f"https://{self.host}/resource/{self.dataset}.json",
                params=params,
                allowed_hosts=(self.host,),
            )
        try:
            ensure_success(response, provider=self.provider_id)
        except UpstreamRateLimited as exc:
            if self._token:
                raise UpstreamRateLimited(
                    f"FMCSA accepted no more requests with your app token. Wait{look_up}",
                    retry_after=_wait_seconds(exc),
                    upstream_status=429,
                    details=instead,
                ) from exc
            raise UpstreamRateLimited(
                "FMCSA's data portal is limiting anonymous requests. Set a free Socrata app "
                "token in PERGAMON_SOCRATA_APP_TOKEN, or import the file once with pergamon "
                f"lakehouse{look_up}",
                retry_after=_wait_seconds(exc),
                upstream_status=429,
                details={
                    "free_token_help": _TOKEN_HELP,
                    "file": f"https://{self.host}/d/{self.dataset}",
                    "import": _IMPORT_FLEETS,
                    **instead,
                },
            ) from exc
        except UpstreamRejected as exc:
            reason = " ".join(response.text.split())[:300]
            raise UpstreamRejected(
                f"{exc.message}: {reason}",
                upstream_status=exc.upstream_status,
                details=exc.details,
            ) from exc
        return response

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "carriers.authority" and isinstance(options, CarrierAuthority):
            return await self._authority(options.usdot_number.lstrip("0"))
        if capability_id != "carriers.search" or not isinstance(options, CarrierSearch):
            raise UpstreamError("Expected carriers.search or carriers.authority")
        if options.needs_monthly:
            return await self._monthly(options)
        local = self._store / FMCSA_FLEETS_PARQUET if self._store else None
        if local and local.is_file():
            split = await asyncio.to_thread(fmcsa_fleets_hold_equipment, local)
            if options.asks_owned and not split:
                raise InvalidOptions(
                    f"{options.needs_full} cannot be answered. {_IMPORT_AGAIN}",
                    details={
                        "file": f"https://{self.host}/d/{self.dataset}",
                        "import": _IMPORT_FLEETS,
                    },
                )
            condition, bound = options.build_duckdb_where()
            rows, matched = await asyncio.to_thread(
                query_fmcsa_fleets, local, condition or "true", bound, options.limit, options.offset
            )
            copied = note_local_copy(local)
            return self._result(options, cast(JsonValue, rows), matched, copied, split=split)
        if not self._token and not options.needs_full:
            return await self._monthly(options)
        try:
            # When this register refuses, the monthly table answers whole. It is what a caller
            # without a token always gets.
            with replaceable():
                if self._wait is None or not self._token:
                    return await self._live(options)
                return await self._patiently(options, self._wait)
        except UpstreamError as exc:
            if not isinstance(exc, UpstreamRateLimited) and exc.upstream_status not in (401, 403):
                raise
            if options.needs_full:
                why = (
                    f"{options.needs_full} is only in this register. FMCSA's monthly table answers "
                    "without a token but cannot filter by it"
                )
                if options.cargo == "household_goods":
                    why += ". For movers, use authority=household_goods instead of cargo"
                elif not options.active_only:
                    why += (
                        ". For movers and carriers that may no longer work for hire, leave out "
                        "active_only and set authority, such as household_goods, with "
                        "authority_status=inactive. That needs no token"
                    )
            elif options.offset:
                why = (
                    "Earlier pages may have come from this register, so this page was not read "
                    "from another table. Wait, or start again with monthly_table=true and offset 0"
                )
            else:
                refused = "The full register refused this search, so the monthly table answered."
                if settings := settings_to_check(exc):
                    refused += (
                        f" It answered HTTP {exc.upstream_status}, which often means a wrong app "
                        f"token. Check {' and '.join(settings)}."
                    )
                # An error of the monthly table is not about the token, so that is noted last.
                answer = await self._monthly(options, refused=refused, keyed=bool(settings))
                for setting in settings:
                    note_refused_key(setting)
                return answer
            exc.message = f"{exc.message}. {why}"
            exc.args = (exc.message,)
            raise

    async def _patiently(self, options: CarrierSearch, wait: float) -> AdapterResult:
        """Hand back a slow search when it finishes, even if the first caller had to leave."""
        now = time.monotonic()
        for old, (started, held) in list(self._searches.items()):
            if held.done() and now - started > _KEEP_FINISHED_SECONDS:
                del self._searches[old]
        key = options.model_dump_json()
        earlier = key in self._searches
        if not earlier:
            if sum(not held.done() for _, held in self._searches.values()) >= _MAX_RUNNING:
                raise UpstreamError(
                    "Several fleet searches are still running. Collect one of those first",
                    headers={"Retry-After": "30"},
                )
            self._searches[key] = (now, asyncio.create_task(self._timed(options)))
        task = self._searches[key][1]
        done, _ = await asyncio.wait({task}, timeout=wait)
        if not done:
            raise UpstreamError(
                "FMCSA is still working on this search. It is running in the background. Call "
                "again with exactly the same options in 30 seconds to collect the answer",
                headers={"Retry-After": "30"},
            )
        self._searches.pop(key, None)
        read_at, result = task.result()
        if earlier:
            note_held(read_at)
        return result

    async def _timed(self, options: CarrierSearch) -> tuple[datetime, AdapterResult]:
        """A search and when it was read, because a later caller may collect it."""
        result = await self._live(options)
        return datetime.now(UTC), result

    async def _live(self, options: CarrierSearch) -> AdapterResult:
        where = options.build_soql_where()
        query_params: dict[str, str | int] = {
            "$select": self._FIELDS,
            "$where": where,
            "$limit": options.limit,
            "$offset": options.offset,
            # Without an order the portal may repeat or skip rows between pages. As text, the
            # number would make it walk the whole table in that order.
            "$order": "dot_number::number",
        }
        if options.sort_by_trucks:
            query_params["$order"] = soql_order("power_units", True, True) + ",dot_number"
        if options.include_total:
            response, total = await asyncio.gather(
                self._read(query_params, owned=options.asks_owned), self._live_total(where)
            )
        else:
            response = await self._read(query_params, owned=options.asks_owned)
            total = None
        day = _loaded(response)
        return self._result(options, response.json(), total, updated=day, loaded=day)

    async def _live_total(self, where: str) -> int | None:
        """How many companies match. Good rows are worth returning without it."""
        try:
            counted = await self._read({"$select": "count(*) as total", "$where": where})
            totals = counted.json()
        except UpstreamError:
            return None
        first = totals[0] if isinstance(totals, list) and totals else None
        return _count(_object(first).get("total"))

    async def _rows(
        self, table: str, query: str, advice: str = "Ask again"
    ) -> tuple[list[dict[str, JsonValue]], str | None]:
        """Rows of a table that answers without a token, and the day it was last loaded."""
        try:
            async with asyncio.timeout(_MONTHLY_READ_SECONDS):
                response = await self._http.get(
                    f"https://{self.host}/resource/{table}.json",
                    params={"$query": query},
                    allowed_hosts=(self.host,),
                    timeout_seconds=_MONTHLY_TIMEOUT_SECONDS,
                )
            ensure_success(response, provider=self.provider_id)
        except UpstreamRateLimited as exc:
            wait = _wait_seconds(exc)
            raise UpstreamRateLimited(
                f"FMCSA's data portal asked for a wait of {wait} seconds. The full register and "
                "the monthly table are both on it. Ask again after that"
                if wait
                else "FMCSA's data portal is limiting requests. Wait a few minutes, then ask again",
                retry_after=wait,
                upstream_status=429,
            ) from exc
        except (TimeoutError, UpstreamError) as exc:
            if isinstance(exc, UpstreamError) and not isinstance(
                exc.__cause__, httpx.TimeoutException
            ):
                raise
            raise UpstreamError(f"FMCSA did not answer in time. {advice}") from exc
        found = response.json()
        if not isinstance(found, list):
            raise UpstreamError(
                "The FMCSA answer could not be read, so it is not evidence that nothing matches"
            )
        return [_object(row) for row in found], _loaded(response)

    async def _total(self, query: str) -> dict[str, JsonValue]:
        """The publisher's count and sums. Good rows are worth returning without them."""
        try:
            counted, _ = await self._rows(self.monthly, query, _NARROW)
        except UpstreamError:
            return {}
        return counted[0] if counted else {}

    async def _monthly_end(self) -> str | None:
        """The newest registration in the monthly table, which is weeks older than its load day."""
        now = datetime.now(UTC)
        today = now.date()
        if self._last_row and self._last_row[0].date() == today:
            note_held(self._last_row[0])
            return self._last_row[1]
        # Whole days are indexed. Parts of the text, or a sort by date, take 15 seconds.
        recent = [today - timedelta(days=back) for back in range(_LAST_ROW_DAYS)]
        days = ",".join(f"'{day:%d}-{_MONTHS[day.month - 1]}-{day:%y}'" for day in recent)
        try:
            async with asyncio.timeout(_LAST_ROW_SECONDS):
                rows, _ = await self._rows(
                    self.monthly, f"SELECT distinct add_date WHERE add_date in({days}) LIMIT 100"
                )
        except (TimeoutError, UpstreamError):
            # The answer then says that this day could not be read.
            note_unread()
            return None
        newest = max((d for row in rows if (d := _written_day(row.get("add_date")))), default=None)
        if newest:
            self._last_row = (now, newest)
        return newest

    async def _monthly(
        self, options: CarrierSearch, *, refused: str = "", keyed: bool = False
    ) -> AdapterResult:
        where = options.build_monthly_where()
        held = options.build_authority_where()
        if options.movers:
            held = f"op_auth_type='{_AUTHORITY['household_goods']}' AND op_auth_status='Active'"
        first = options.monthly_order()
        select, order = "*", "dot_number"
        join = group = ""
        totals = (
            "count(*) as total,count(distinct legal_name) as names,"
            f"sum(case({_DOUBTFUL},0,true,nbr_power_unit::number)) as trucks,"
            f"sum(case({_DOUBTFUL},1,true,0)) as doubtful,"
            f"sum(case(substring(mcs150_date,8,2) in({_last_years()}),0,true,1)) as old"
        )
        if phrase := options.name or options.dba_name:
            whole = _named(spellings(phrase, most=4))
            totals += (
                f",sum(case({whole},1,true,0)) as phrase,sum(case({_DOUBTFUL},0,{whole},"
                "nbr_power_unit::number,true,0)) as phrase_trucks"
            )
        cells = "dot_number,legal_name,dba_name,nbr_power_unit,driver_total,mcs150_date"
        if held:
            # Ordering by the text number makes the portal walk the whole table in that order.
            select, order = "dot_number", "dot_number::number"
            listed = (
                f"(SELECT usdot_number FROM @{self.authorities} WHERE {held} "
                "GROUP BY usdot_number) AS a ON @a.usdot_number=dot_number"
            )
            # One company can hold the same authority on two dockets, so group either way. For a
            # place or a name a plain join is faster. For the whole country it is slower.
            placed = options.state or options.city or options.zip_prefix
            if options.movers:
                join = f" LEFT OUTER JOIN {listed}"
                where += (
                    " AND (@a.usdot_number is not null OR "
                    f"(carrier_operation in('B','C') AND {_named(_MOVER_WORDS)}))"
                )
            elif placed or options.name or options.any_name or options.dba_name:
                join = f" JOIN @{self.authorities} AS a ON @a.usdot_number=dot_number"
                where += " AND " + held.replace("op_auth", "@a.op_auth")
                group = f" GROUP BY {cells if first else 'dot_number'}"
            else:
                join = f" JOIN {listed}"
        condition = f" WHERE {where}" if where else ""
        page = self._rows(
            self.monthly,
            f"SELECT {select}{join}{condition}{group} "
            f"ORDER BY {','.join([*first, order])} LIMIT {options.limit} OFFSET {options.offset}",
            _NARROW,
        )
        summed: dict[str, JsonValue] = {}
        if options.include_total:
            (rows, loaded), summed, end = await asyncio.gather(
                page,
                self._total(
                    f"SELECT {cells}{join}{condition} GROUP BY {cells} |> SELECT {totals}"
                    if group
                    else f"SELECT {totals}{join}{condition}"
                ),
                self._monthly_end(),
            )
        else:
            (rows, loaded), end = await asyncio.gather(page, self._monthly_end())
        total = _count(summed.get("total"))
        held_by: dict[str, list[JsonValue]] | None = None
        if held:
            # Sorting whole rows in a join is slow, so it finds the numbers and this reads them.
            # Two plain reads also give each table's own date.
            found = [str(row.get("dot_number")) for row in rows]
            numbers = ",".join(f"'{n}'" for n in found if n.isdigit()) or "''"
            (full, loaded), (granted, _) = await asyncio.gather(
                self._rows(self.monthly, f"SELECT * WHERE dot_number in({numbers}) LIMIT 100"),
                self._rows(
                    self.authorities,
                    f"SELECT * WHERE usdot_number in({numbers}) LIMIT 5000",
                ),
            )
            by_number = {str(row.get("dot_number")): row for row in full}
            rows = [by_number.get(n, {}) for n in found]
            held_by = {}
            for row in sorted(
                granted, key=lambda r: (str(r.get("op_auth_type")), str(r.get("docket_number")))
            ):
                held_by.setdefault(str(row.get("usdot_number")), []).append(_authority_facts(row))
        return self._result(
            options,
            cast(JsonValue, rows),
            total,
            summed=summed,
            updated=end,
            loaded=loaded,
            held_by=held_by,
            monthly=True,
            refused=refused,
            keyed=keyed,
        )

    async def _authority(self, dot: str) -> AdapterResult:
        where = f"WHERE usdot_number='{dot}'"
        (rows, updated), (filed, _) = await asyncio.gather(
            self._rows(
                self.authorities,
                f"SELECT * {where} ORDER BY op_auth_type,docket_number LIMIT 1000",
            ),
            self._rows(self.policies, f"SELECT * {where} ORDER BY effective_date DESC LIMIT 1000"),
        )
        url = f"https://{self.host}/d/{self.authorities}"
        urls = [url, f"https://{self.host}/d/{self.policies}"]
        notes = [
            f"FMCSA updates this register daily. Last update {updated or 'could not be read'}."
        ]
        company: dict[str, JsonValue] = {"usdot_number": dot, "record_url": _record_url(dot)}
        policies: list[JsonValue] = []
        for row in filed:
            # The publisher repeats a policy once for each authority it covers.
            if (policy := _policy_facts(row)) not in policies:
                policies.append(policy)
        if rows:
            first = rows[0]
            company |= {
                "legal_name": _word(first.get("legal_name")),
                "dba_names": cast(
                    JsonValue,
                    list(dict.fromkeys(n for r in rows if (n := _word(r.get("dba_name"))))),
                ),
                "address": _place(
                    first,
                    "bus_street_po",
                    "bus_colonia",
                    "bus_city",
                    "bus_state_code",
                    "bus_zip_code",
                ),
                "country": _word(first.get("bus_ctry_code")),
                "phone": _word(first.get("bus_telno")),
                "mailing_address": _place(
                    first,
                    "mail_street_po",
                    "mail_colonia",
                    "mail_city",
                    "mail_state_code",
                    "mail_zip_code",
                ),
                # The column says undeliverable, but true means that mail arrives.
                "address_accepts_mail": _yes(first.get("bus_undeliverable_mail")),
                "mailing_address_accepts_mail": _yes(first.get("mail_undeliverable_mail")),
                "mexican_tax_id": _word(first.get("rfc_number")),
            }
            notes.append(
                "Cargo insurance is filed only where cargo_insurance_required is true, so a false "
                "there does not mean uninsured. insurance_on_file_usd is liability "
                "cover. A broker's bond amount is in insurance."
            )
        else:
            census, _ = await self._rows(self.monthly, f"SELECT * WHERE dot_number='{dot}' LIMIT 1")
            urls.append(f"https://{self.host}/d/{self.monthly}")
            if census:
                known = _monthly_facts(census[0])
                company |= {k: v for k, v in known.items() if k != "record_url"}
                notes.append(
                    "This company is in FMCSA's monthly table of active carriers but has no "
                    "operating authority on file. In-state haulers and private fleets do not "
                    "need one. See operating_area and private_fleet."
                )
            else:
                notes.append(
                    "FMCSA lists no operating authority for this number, and it is not in the "
                    "monthly table of active carriers. Check the number. An inactive in-state or "
                    "private carrier, or one that registered in the last two months, can also be "
                    "missing from both."
                )
        active = sum(row.get("op_auth_status") == "Active" for row in rows)
        untold = sum(not _word(row.get("op_auth_status")) for row in rows)
        if untold:
            notes.append(f"FMCSA gives no status for {untold} of the authorities on file.")
        elif rows and not active:
            notes.append(
                "None of the authorities on file is active. An insurance filing does not make one "
                "active."
            )
        kinds = [as_object(policy)["kind"] for policy in policies]
        filings = len(kinds) - kinds.count(_CANCELLED)
        if not filings:
            notes.append("No active or pending insurance filing is on file for this number.")
        notes += _ending(policies, insured="liability" in kinds)
        name = str(company.get("legal_name") or "")
        facts: dict[str, JsonValue] = {
            **company,
            "authorities": [_authority_facts(row) for row in rows],
            "insurance": policies,
        }
        # A record on file can be inactive, so a reader of the record alone needs both counts.
        counts: dict[str, JsonValue] = {
            "authority_count": len(rows),
            "active_authority_count": active,
        }
        return AdapterResult(
            data={
                "carrier": facts,
                **counts,
                "insurance_filing_count": filings,
                "cancellation_notice_count": len(policies) - filings,
                "data_date": updated,
                "note": " ".join(notes),
            },
            primitives=[self._organization(facts | counts)] if name else [],
            source_urls=urls,
        )

    def _organization(self, facts: dict[str, JsonValue]) -> Organization:
        dot, name = str(facts["usdot_number"]), str(facts["legal_name"])[:300]
        return Organization(
            id=f"{self.provider_id}:{dot}",
            provider=self.provider_id,
            title=name,
            name=name,
            legal_name=name,
            headquarters=cast("str | None", facts.get("address")),
            identifiers={"usdot_number": dot},
            url=str(facts["record_url"]),
            attributes=facts,
        )

    def _result(
        self,
        options: CarrierSearch,
        rows: JsonValue,
        total: int | None,
        copied: str | None = None,
        *,
        updated: str | None = None,
        loaded: str | None = None,
        held_by: dict[str, list[JsonValue]] | None = None,
        summed: dict[str, JsonValue] | None = None,
        monthly: bool = False,
        split: bool = True,
        refused: str = "",
        keyed: bool = False,
    ) -> AdapterResult:
        carriers: list[JsonValue] = []
        wanted = WantedName(options.name) if options.name else None
        items: list[Primitive] = []
        if not isinstance(rows, list) or (not rows and options.offset < (total or 0)):
            raise UpstreamError(
                "The FMCSA register answer could not be read, so it is not evidence that no "
                "company matches"
            )
        found = rows
        for raw in found:
            row = _object(raw)
            facts = _monthly_facts(row) if monthly else _full_facts(row, split=split)
            if not facts["usdot_number"] or not facts["legal_name"]:
                continue
            if held_by is not None:
                facts["authorities"] = held_by.get(str(facts["usdot_number"]), [])
            if options.movers:
                granted = [as_object(one) for one in as_list(facts["authorities"]) or []]
                facts["mover_evidence"] = (
                    "federal household goods authority"
                    if any(
                        one["type"] == _AUTHORITY["household_goods"] and one["status"] == "Active"
                        for one in granted
                    )
                    else "name only, works in-state"
                )
                facts["name_says_mover"] = _says_mover(facts)
            if wanted:
                ranks = [wanted.rank(str(facts.get(column) or "")) for column in _NAME_COLUMNS]
                near = [rank for rank in ranks if rank is not None]
                facts["name_match"] = MATCHES[min(near)] if near else "part_of_a_word"
            carriers.append(facts)
            items.append(self._organization(facts))
        shown = [as_object(c) for c in carriers]
        doubtful = sum(c["count_warning"] is not None for c in shown)
        today = datetime.now(UTC).date()
        since = max(
            (d for d in (options.registered_since, options.updated_since) if d), default=None
        )
        recent = monthly and since and since > today - timedelta(days=_MONTHLY_LAG_DAYS)
        # The table holds nothing for these dates, so an empty answer is not a zero.
        beyond = monthly and since and (since.isoformat() > updated if updated else recent)
        if beyond and not found:
            total = None
        end = options.offset + len(found)
        more = len(found) == options.limit and (total is None or end < total)
        notes = [
            "Each company files its own counts. Check counts_filed. Power units are trucks, "
            "truck tractors, buses, vans and limousines together, owned and leased. Local fleets "
            "outside FMCSA rules may be missing."
        ]
        not_given: list[JsonValue] = []
        if monthly:
            not_given = list(FLEET_MEASURES)
        elif not split:
            not_given = ["straight_trucks", "equipment"]
            notes.append(f"{_IMPORT_AGAIN}.")
        else:
            notes.append(
                "equipment counts each kind of vehicle, owned, term leased and trip leased. A "
                "null there was left blank. It is unknown and not zero. Hazmat tank trucks have a "
                "count on the form and none in this file. The register never leaves total_trucks "
                "blank, so a 0 there can also mean that nothing was filed."
            )
        if options.asks_owned:
            notes.append(
                "This list holds only companies that filed how many straight trucks they own. A "
                "company that left it blank is missing, even if it owns enough."
            )
        if wanted:
            notes.append(CANDIDATE_NOTE)
        if doubtful:
            notes.append(
                f"{doubtful} of these counts look like filing errors. See count_warning. "
                "min_drivers skips many of them."
            )
        urls = [f"https://{self.host}/d/{self.monthly if monthly else self.dataset}"]
        if monthly:
            notes.append(
                "From FMCSA's monthly table of active companies. "
                + (
                    f"Its newest company registered on {updated}, so later changes are missing. "
                    if updated
                    else "Its last day could not be read. It usually ends two weeks before the "
                    "load date. "
                )
                + f"FMCSA loaded it on {loaded or 'a date that could not be read'}. It has no "
                "cargo, safety rating or officers. Its only vehicle count is power units, so it "
                "cannot show how many are trucks or how many are owned. Emails and phones are "
                "what each company filed, and some belong to one person."
            )
            if beyond or recent:
                notes.append(
                    (
                        f"This table cannot answer for {since} or later. "
                        if beyond
                        else "It misses the last weeks of the dates you asked for. "
                    )
                    + "An empty answer is not a no. FMCSA's full register is newer. It needs a "
                    "free token in PERGAMON_SOCRATA_APP_TOKEN and has no authority, interstate "
                    "or private fleet filter."
                    + (
                        " This search reads the monthly table even with a token, because of "
                        "movers, authority, authority_status, interstate, private_fleet or "
                        "monthly_table."
                        if options.needs_monthly
                        else ""
                    )
                )
        elif copied:
            notes.append(
                f"From your local copy of FMCSA's full register, imported {copied}. The "
                "publisher's file can be older than that."
            )
        else:
            notes.append(
                "From FMCSA's full register, last updated "
                f"{updated or 'on a date that could not be read'}."
            )
        sums = _sums(summed or {}) if total else {}
        if sums:
            left_out = sums["doubtful_counts_left_out"]
            notes.append(
                "power_units_total adds up all matches"
                + (
                    f", without the {left_out:,} counts that look like filing errors"
                    if left_out
                    else ""
                )
                + ". One owner can hold several USDOT numbers and the register does not link "
                "them, so it is not one company's fleet."
            )
        if (whole := sums.get("companies_with_the_whole_name", 0)) > 1:
            notes.append(
                f"{whole:,} companies carry the whole name, with "
                f"{sums['their_power_units']:,} power units together"
                + (", counted the same way" if sums["doubtful_counts_left_out"] else "")
                + ". In a franchise each owner files apart, so no single count covers the brand."
            )
        if old := sums.get("counts_filed_over_two_years_ago"):
            notes.append(
                f"{old:,} of all matches last filed their count more than two years ago. Set "
                f"updated_since, such as {today.year - 1}-01-01, for recent ones."
            )
        if options.city:
            notes.append(
                "Cities match as each company wrote them, with common short forms. A misspelled "
                "city is missed. zip_prefix finds those."
            )
        if held_by is not None:
            urls.append(f"https://{self.host}/d/{self.authorities}")
            notes.append(
                "Authorities come from FMCSA's daily register. "
                + (
                    "In-state movers do not need one, so they are found by their name, and one "
                    "with another kind of name is missing. A holder where name_says_mover is "
                    "false often has another main trade."
                    if options.movers
                    else "In-state companies do not need one, so in-state movers are missing here. "
                    "Set movers=true in place of authority to add them."
                    if options.authority == "household_goods"
                    else "In-state companies do not need one, so they are missing here. Search "
                    "those by name with interstate=false."
                )
            )
            if (options.authority_status or "active") != "active":
                notes.append(
                    "A company can hold one authority twice with different statuses. Read "
                    "authorities before you say it lost one."
                )
            if options.authority and options.authority.endswith(("_broker", "_forwarder")):
                notes.append("Most brokers and forwarders run no trucks and are missing here.")
        if refused:
            notes.append(refused)
            if more:
                notes.append(
                    f"More may match. For the next page set monthly_table=true and offset={end}."
                )
        if len(found) > len(carriers):
            notes.append(
                f"{len(found) - len(carriers)} companies had no name or number and were left out."
            )
        if not found and not beyond:
            notes.append(
                "No more companies after this offset."
                if options.offset
                else "No company in this table fits every filter."
            )
        if found and not carriers:
            raise UpstreamError(
                "The FMCSA register listed companies that could not be read, so this is not "
                "evidence that no company matches"
            )
        untold = options.include_total and total is None and not beyond
        if untold:
            notes.append("The total could not be read.")
        return AdapterResult(
            data={
                "carriers": carriers,
                "count": len(carriers),
                "total": total,
                **sums,
                "table": "monthly" if monthly else "local copy" if copied else "full register",
                "data_date": updated,
                "table_loaded": loaded,
                "local_copy_imported": copied,
                "measures_not_given": not_given,
                "note": " ".join(notes),
            },
            primitives=items,
            source_urls=urls,
            # After a refusal the next page could come from the other table, so give no cursor.
            page=Page(total=total, next_cursor=str(end) if more and not refused else None),
            # The monthly table cannot stand in for the newest weeks.
            partial=bool(untold or beyond or recent),
            # After a refusal the full register can answer the same call later. If it refused the
            # token, the newest weeks need the right one and not another try.
            retry_helps=bool(untold or (refused and not keyed) or not (beyond or recent)),
        )


class FindDatasets(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str = Field(
        min_length=2,
        max_length=200,
        description="The record and place, such as building permits Austin.",
    )
    column: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="Keep tables with this word in a column name, such as contractor or area.",
    )
    limit: int = Field(default=10, ge=1, le=25)


# Words of a portal's name that say nothing about its place.
_NO_PLACE = frozenset(
    "access airports and area assessment assets campaign cannabis capital career catalog catalogue "
    "celebrating center centers cities city claims college comission commission communications "
    "community connect contracts control controller county covid dashboard dashboards data "
    "department disease education energy exchange expenditures federal finance financial fiscal "
    "focus fusion geohub government health hub impact information insights institutes internal "
    "inventory library local management marketplace medical medicine metro national numbers open "
    "opendata performance permitting plan platform point police portal prevention product program "
    "public published region regional reporting reports research school schools spending state "
    "states station sustainability sustainable territory the town transparency transparent "
    "transportation view water".split()
)
# A table about one kind of permit is rare. Most cities keep every kind in the general one.
_GENERAL_TABLES = (
    (re.compile(r"\bpermit", re.I), "building permits"),
    (re.compile(r"\blicen[cs]", re.I), "business licenses"),
    (re.compile(r"\binspect", re.I), "inspections"),
    (re.compile(r"\bviolat", re.I), "violations"),
)
# Words of a question that no table uses to describe itself.
_ASIDE = (
    STOPWORDS
    | REQUEST_VERBS
    | frozenset(
        "week month quarter year today recent recently last latest past new newest current pulled "
        "filed issued got companies company firms contractors contractor builders list "
        "all".split()
    )
)
_MOST_PORTALS = 3


def _place_words(pub: Publisher) -> set[str]:
    names = {w for w in re.findall(r"[a-z]{4,}", pub.name.casefold()) if w not in _NO_PLACE}
    return names | ({"nyc"} if "nyc" in pub.name.casefold() else set())


class OpenDataFinder(SourceAdapter):
    """Search table names, descriptions and columns across every Socrata portal at once."""

    provider_id = "open-data-finder"
    host = "api.us.socrata.com"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._token = settings.socrata_app_token
        self._portals = {
            pub.host: pub for pub in publishers() if pub.platform == "socrata" and pub.sample
        }
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"datasets.find"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Open Data Finder",
            description=(
                "Find which city, county, state or federal table holds a fact: building "
                "permits, property records, licenses, inspections, violations and more."
            ),
            homepage="https://dev.socrata.com/docs/other/discovery",
            license="Check the license on each dataset before reuse.",
            attribution="Socrata Discovery API and each dataset's publisher",
            capabilities=(
                CapabilityDescriptor(
                    id="datasets.find",
                    summary=(
                        "Find tables across all Socrata portals by topic, place and column, "
                        "ready to filter: building permits, property owners, square footage, "
                        "business licenses, inspections."
                    ),
                    input_model=FindDatasets,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "datasets.find" or not isinstance(options, FindDatasets):
            raise InvalidOptions("Expected datasets.find")
        try:
            response = await self._catalog(self.host, options.query)
        except UpstreamError as exc:
            return await self._own_catalogs(options, exc)
        return await self._place_first(options, self._read(options, response))

    async def _place_first(self, options: FindDatasets, result: AdapterResult) -> AdapterResult:
        """Put the tables of the city, county or state in the question before those of others.

        The shared catalog matches words. It ranks a table that says demolition in another county
        above the permits of the city that was asked for.
        """
        portals, rest = self._named_portals(options.query)
        data = as_object(result.data)
        tables = [as_object(table) for table in as_list(data["datasets"]) or []]
        general = next((name for kind, name in _GENERAL_TABLES if kind.search(rest)), None)
        if not portals:
            return result
        ours = [table for table in tables if table["provider"] == portals[0].id]
        named = any(general and general in str(table["title"]).casefold() for table in ours)
        if ours and tables[0] == ours[0] and (named or not general):
            return result
        topic = " ".join(word for word in rest.split() if word.casefold() not in _ASIDE)
        searches = [topic] if topic else []
        # Permits and licenses of every kind stand in one table, so it leads.
        if general and topic.casefold() != general:
            leads = general in {"building permits", "business licenses"}
            searches.insert(0 if leads else len(searches), general)
        own: dict[str, tuple[dict[str, JsonValue], Primitive]] = {}
        urls: list[str] = []
        unread = ""
        everything = options.model_copy(update={"column": None})
        for query in searches:
            try:
                response = await self._catalog(self.host, query, only=portals[0].host)
                read = self._read(everything, response, only=portals[0].host)
            except UpstreamError:
                unread = f"The own tables of {portals[0].name} could not be read in full. "
                continue
            urls += read.source_urls
            found = map(as_object, as_list(as_object(read.data)["datasets"]) or [])
            pairs = list(zip(found, read.primitives, strict=True))
            if query == general:
                # The general table is the one with that name. The rest only share a word.
                pairs = [p for p in pairs if general in str(p[0]["title"]).casefold()][:3]
            for table, item in pairs:
                own.setdefault(str(table["dataset_id"]), (table, item))
        if unread:
            result.partial = True
            data["note"] = unread + str(data["note"])
        if not own:
            return result
        if options.column:
            wanted = options.column.casefold()
            for table, _ in own.values():
                names = [str(as_object(c)["id"]) for c in as_list(table["columns"]) or []]
                if not any(wanted in name.casefold() for name in names):
                    table["no_column_named"] = options.column
        held = {(str(table["provider"]), str(table["dataset_id"])) for table, _ in own.values()}
        others = [
            (table, item)
            for table, item in zip(tables, result.primitives, strict=True)
            if (str(table["provider"]), str(table["dataset_id"])) not in held
        ]
        # Leave room for other places, because a county or state can hold the city's records.
        kept = [*list(own.values())[: max(1, options.limit - min(3, len(others)))], *others]
        kept = kept[: options.limit]
        note = f"Tables of {portals[0].name} come first, because the question names the place. "
        if any("no_column_named" in table for table, _ in kept):
            note += (
                f"Those marked no_column_named have no column called {options.column}. The city "
                "can name it otherwise, such as contact or applicant, so read their columns. "
            )
        data["datasets"] = [table for table, _ in kept]
        data["count"] = len(kept)
        data["note"] = note + str(data["note"])
        result.data = data
        result.primitives = [item for _, item in kept]
        result.source_urls = [*urls, *result.source_urls]
        return result

    async def _catalog(self, host: str, query: str, *, only: str | None = None) -> HttpResult:
        """Search the catalog of all portals, or the copy that each portal serves of its own."""
        params: dict[str, str | int | float | bool | None] = {
            "q": query,
            "only": "datasets",
            "limit": 60,
        }
        if only or host != self.host:
            params["domains"] = only or host
        response = await self._http.get(
            f"https://{host}/api/catalog/v1",
            params=params,
            headers={"X-App-Token": self._token} if self._token else None,
            allowed_hosts=(host,),
        )
        ensure_success(response, provider=self.provider_id)
        return response

    def _named_portals(self, query: str) -> tuple[list[Publisher], str]:
        """Portals of the place in a question, and the question without that place."""
        words = re.findall(r"[\w'-]+", query)
        asked = {word.casefold() for word in words}
        if "new york city" in query.casefold():
            asked.add("nyc")
        held = [(asked & _place_words(pub), pub) for pub in self._portals.values()]
        most = max((len(found) for found, _ in held), default=0)
        best = [(found, pub) for found, pub in held if most and len(found) == most]
        # The shortest name is the place itself and not one of its departments.
        best.sort(key=lambda item: (len(_place_words(item[1])), item[1].name))
        used = {word for found, _ in best[:_MOST_PORTALS] for word in found}
        if "nyc" in used:
            used |= {"new", "york", "city"}
        rest = " ".join(word for word in words if word.casefold() not in used)
        return [pub for _, pub in best[:_MOST_PORTALS]], rest or query

    async def _own_catalogs(self, options: FindDatasets, refusal: UpstreamError) -> AdapterResult:
        """The shared catalog is closed. Each portal still answers for its own tables."""
        portals, query = self._named_portals(options.query)
        read: list[AdapterResult] = []
        failed: list[str] = []
        for pub in portals:
            try:
                response = await self._catalog(pub.host, query)
                read.append(self._read(options, response, only=pub.host))
            except UpstreamError as exc:
                failed.append(f"{pub.host}: {exc.message}")
        if not read:
            tried = " ".join(failed) or (
                "Name a city, county or state in the question, and its own portal is asked instead."
            )
            refusal.message = f"{refusal.message} {tried}"
            refusal.args = (refusal.message,)
            raise refusal
        kept: list[tuple[JsonValue, Primitive]] = []
        for result in read:
            found = as_list(as_object(result.data)["datasets"]) or []
            kept += zip(found, result.primitives, strict=True)
        kept = kept[: options.limit]
        names = ", ".join(pub.name for pub in portals)
        note = (
            f"The shared Socrata catalog could not be read ({refusal.message}) These tables come "
            f"from the own catalogs of {names}, searched for: {query}. Other places were not "
            "searched. Add filters to next_call using these column IDs."
        )
        if failed:
            note += f" Not read: {' '.join(failed)}"
        lacking = sum(cast(int, as_object(r.data)["without_column"]) for r in read)
        if lacking and not kept:
            note += str(as_object(read[0].data)["note"]).partition("datasets.search.")[2]
        return AdapterResult(
            data={
                "datasets": [row for row, _ in kept],
                "count": len(kept),
                "matches_on_unregistered_portals": 0,
                "without_column": lacking,
                "note": note,
            },
            primitives=[item for _, item in kept],
            source_urls=[url for result in read for url in result.source_urls],
            upstream_status=200,
            partial=True,  # The shared catalog covers more places than these portals.
        )

    def _read(
        self, options: FindDatasets, response: HttpResult, only: str | None = None
    ) -> AdapterResult:
        payload = as_object(response.json())
        results = payload.get("results")
        matched = optional_int(payload.get("resultSetSize"))
        if not isinstance(results, list) or (matched and not results):
            raise UpstreamError(
                "The Socrata catalog answer could not be read, so it is not evidence that no "
                "table holds this"
            )
        found: list[JsonValue] = []
        skipped = 0
        items: list[Primitive] = []
        other = 0
        lacking: list[str] = []
        wanted = options.column.casefold() if options.column else None
        for raw in results:
            row = _object(raw)
            resource = _object(row.get("resource"))
            host = _word(_object(row.get("metadata")).get("domain"))
            key, title = _word(resource.get("id")), _word(resource.get("name"))
            # Without its column names a table cannot be tested for the wanted column.
            untested = wanted and not isinstance(resource.get("columns_field_name"), list)
            if not key or not title or not host or untested:
                skipped += 1
                continue
            names = [str(n) for n in as_list(resource.get("columns_field_name") or [])]
            labels = [str(n) for n in as_list(resource.get("columns_name") or [])]
            kinds = [str(n) for n in as_list(resource.get("columns_datatype") or [])]
            if wanted and not any(wanted in n.casefold() for n in [*names, *labels]):
                lacking.append(title)
                continue
            pub = self._portals.get(host)
            if pub is None or (only and host != only):
                other += 1
                continue
            if len(found) == options.limit:
                break
            columns = [
                {"id": n, "type": k}
                for n, k in zip_longest(names, kinds[: len(names)])
                if not n.startswith(":")
            ]
            updated = _word(resource.get("data_updated_at") or resource.get("updatedAt"))
            facts: dict[str, JsonValue] = {
                "provider": pub.id,
                "dataset_id": key,
                "title": title,
                "publisher": pub.name,
                "updated": updated[:10] if updated else None,
                "columns": cast(JsonValue, columns[:80]),
                "column_count": len(columns),
                "next_call": {
                    "provider": pub.id,
                    "capability": "records.query",
                    "options": {"dataset_id": key, "limit": 5},
                },
            }
            found.append(facts)
            items.append(
                Dataset(
                    id=f"{pub.id}:{key}",
                    provider=self.provider_id,
                    title=title[:300],
                    name=title[:300],
                    publisher=pub.name,
                    url=f"{pub.base}/d/{key}",
                    identifiers={"dataset_id": key, "portal": pub.id},
                    attributes={"next_call": facts["next_call"], "updated": facts["updated"]},
                )
            )
        if results and skipped == len(results):
            raise UpstreamError(
                "The Socrata catalog listed tables that could not be read, so this is not "
                "evidence that no table holds this"
            )
        without = ""
        if lacking and not found:
            without = (
                f" {len(lacking)} tables fit the words but have no column named "
                f"{options.column}, such as {'; '.join(lacking[:3])}. Leave out column to see "
                "them. A portal can name it otherwise, such as contact or applicant."
            )
        return AdapterResult(
            data={
                "datasets": found,
                "count": len(found),
                "matches_on_unregistered_portals": other,
                "without_column": len(lacking),
                "note": (
                    "Covers Socrata portals. Add filters to next_call using these column IDs. "
                    "For CKAN and Opendatasoft cities, find the portal with "
                    "search_capabilities and use its datasets.search."
                    + (f" {skipped} tables could not be read and were left out." if skipped else "")
                    + without
                ),
            },
            primitives=items,
            source_urls=[response.url],
            upstream_status=response.status_code,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [FmcsaCensusAdapter(settings, http), OpenDataFinder(settings, http)]
