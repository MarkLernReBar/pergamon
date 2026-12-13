"""Plan a license cohort by city register, trade, geography and local calendar date."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pergamon.intents import Route, call
from pergamon.research import RecordCall

CITY = "https://data.cityofchicago.org"
CURRENT = "uupf-x98q"
HISTORY = "r5kz-chrr"
CONTRACTS = "rsxa-ify5"
LICENSE = (
    "account_number",
    "site_number",
    "license_id",
    "license_number",
    "legal_name",
    "doing_business_as_name",
    "address",
    "city",
    "state",
    "zip_code",
    "license_description",
    "business_activity",
    "business_activity_id",
    "license_status",
    "license_start_date",
    "expiration_date",
)
COUNTS = ("licenses", "operators")
ACTIVITIES = {
    "902": "Heating, Ventilation and Air Conditioning Services - Commercial",
    "901": "Heating, Ventilation and Air Conditioning Services - Residential",
}


# New York City: the Department of Consumer and Worker Protection issued-license register.
NYC = "https://data.cityofnewyork.us"
NYC_SITE = "new-york"
NYC_REGISTER = "w7w3-xahh"
BOROUGHS = ("Bronx", "Brooklyn", "Manhattan", "Queens", "Staten Island")
# The publisher opens renewal before the term ends. Only an expiration date not yet
# reached makes such a license in term, so the date is always part of the filter.
IN_TERM = ("Active", "Ready for Renewal")
# Publisher column, then the name this module reads it under. Chicago names are reused
# so the license reading and the federal check cite the same fact paths.
NYC_FIELDS = (
    ("license_nbr", "license_number"),
    ("business_unique_id", "account_number"),
    ("business_name", "legal_name"),
    ("dba_trade_name", "doing_business_as_name"),
    ("business_category", "business_category"),
    ("license_type", "license_type"),
    ("license_status", "license_status"),
    ("license_creation_date", "license_start_date"),
    ("lic_expir_dd", "expiration_date"),
    ("address_building", "address_building"),
    ("address_street_name", "address_street_name"),
    ("address_borough", "address_borough"),
    ("address_city", "city"),
    ("address_state", "state"),
    ("address_zip", "zip_code"),
)
NYC_COLUMNS = tuple(alias for _, alias in NYC_FIELDS)
NYC_SELECT = "license_nbr as id," + ",".join(
    column if column == alias else f"{column} as {alias}" for column, alias in NYC_FIELDS
)
NYC_ACTIVE = ("licenses",)
# Trade words in a question, mapped to the register's own category value.
NYC_TRADES = {
    "Home Improvement Contractor": r"\bhome[- ]improvement\b",
    "Electronic & Home Appliance Service Dealer": r"\b(?:home )?appliance (?:service|repair)\b",
}
_NOUN = r"\b(?:operators?|contractors?|dealers?|business(?:es)?|license[ds]?|companies|firms?)\b"
_HVAC = r"\bhvac\b|\bheating (?:and |& )?(?:ventilation|cooling)\b"
_BOROUGH = "|".join(re.escape(b.casefold()) for b in BOROUGHS)
_NEW_YORK = rf"\bnew york(?: city)?\b|\bnyc\b|\b(?:{_BOROUGH})\b"
_BROAD = r"\b(?:serving|licensed to (?:work|operate) in|including suburbs|outside)\b"
_LICENSED = r"\b(?:licen[sc]ed?|licensing|registered|registry|active)\b"
_PAST = r"\b(?:as of|expired|revoked|previously|historical|20\d{2})\b"


class LicenseCohort(Route):
    as_of: date
    activity: str
    local_only: bool
    market: Literal["chicago", "new-york"] = "chicago"
    boroughs: tuple[str, ...] = ()


def city_query(dataset: str, select: str, where: str, order: str | None = None) -> RecordCall:
    return call(
        "socrata",
        "records.query",
        site="chicago",
        dataset_id=dataset,
        select=select,
        where=where,
        order=order,
        limit=20,
    )


def _register(dataset: str, where: str) -> list[RecordCall]:
    return [
        city_query(
            dataset,
            "license_id as id," + ",".join(LICENSE),
            where,
            "account_number,site_number,license_id",
        ),
        city_query(
            dataset, "count(*) as licenses,count(distinct account_number) as operators", where
        ),
    ]


def _quote(values: tuple[str, ...]) -> str:
    return ",".join("'" + value + "'" for value in values)


def new_york_where(category: str, day: date, boroughs: tuple[str, ...]) -> str:
    criteria = [
        f"business_category='{category}'",
        f"license_status in({_quote(IN_TERM)})",
        f"lic_expir_dd >= '{day}T00:00:00.000'",
    ]
    if boroughs:
        criteria.append(f"address_borough in({_quote(boroughs)})")
    return " AND ".join(criteria)


def new_york_query(select: str, where: str, order: str | None = None) -> RecordCall:
    return call(
        "socrata",
        "records.query",
        site=NYC_SITE,
        dataset_id=NYC_REGISTER,
        select=select,
        where=where,
        order=order,
        limit=20,
    )


def _new_york(q: str, category: str) -> Route:
    if re.search(_PAST, q):
        return Route(unsupported="Only currently issued, in-term licenses can be checked here.")
    if re.search(r"\bnew york state\b|\bupstate\b|\blong island\b|\bwestchester\b", q):
        return Route(unsupported="The New York cohort covers the New York City register only.")
    named = tuple(b for b in BOROUGHS if re.search(rf"\b{re.escape(b.casefold())}\b", q))
    broad = bool(re.search(_BROAD, q))
    boroughs = () if broad else (named or BOROUGHS)
    day = datetime.now(ZoneInfo("America/New_York")).date()
    where = new_york_where(category, day, boroughs)
    area = (
        "all listed addresses"
        if broad
        else ", ".join(boroughs) + (" addresses only" if named else " (the five boroughs) only")
    )
    return LicenseCohort(
        kind="contractors",
        market="new-york",
        as_of=day,
        activity=category,
        local_only=not broad,
        boroughs=boroughs,
        scope=f"New York City Department of Consumer and Worker Protection licenses in term on "
        f"{day}, {category}: publisher status Active or Ready for Renewal and an expiration "
        f"date not before {day}. {area[0].upper() + area[1:]}. One row per DCWP business.",
        calls=[
            new_york_query(NYC_SELECT, where, "business_unique_id,license_nbr"),
            new_york_query(
                "count(*) as licenses,count(distinct business_unique_id) as operators", where
            ),
            new_york_query("count(*) as licenses", where + f" AND license_status='{IN_TERM[0]}'"),
        ],
    )


def interpret(question: str) -> Route | None:
    q = question.casefold()
    hvac = bool(re.search(_HVAC, q))
    category = next((c for c, pattern in NYC_TRADES.items() if re.search(pattern, q)), None)
    if not (hvac or category) or not re.search(_NOUN, q):
        return None
    if hvac and re.search(_NEW_YORK, q) and not re.search(r"\bchicago\b", q):
        return Route(
            unsupported="The New York register has no HVAC category. "
            "HVAC licensing there is not covered here."
        )
    if category and not hvac:
        if re.search(_NEW_YORK, q):
            return _new_york(q, category)
        if not re.search(_LICENSED, q):
            return None
        if re.search(r"\bchicago\b", q):
            return Route(unsupported="The Chicago license cohort covers HVAC only.")
        if re.search(r"\b(?:in|around|based|near|for)\s+\w+", q):
            return Route(unsupported="This trade cohort currently covers New York City only.")
        return Route(clarify="Which city? New York City covers this trade.")
    return _chicago(q)


def _chicago(q: str) -> Route | None:
    if not re.search(r"\bchicago\b", q):
        if not re.search(r"\b(?:in|around|based|near|for)\s+\w+", q):
            return Route(clarify="Which city and commercial or residential licensing activity?")
        return Route(unsupported="The HVAC license cohort currently covers Chicago only.")
    if re.search(r"\b(?:as of|expired|revoked|previously|historical|20\d{2})\b", q):
        return Route(unsupported="Only currently issued, in-term licenses can be checked here.")
    codes = [code for code, title in ACTIVITIES.items() if title.split()[-1].lower() in q]
    if len(codes) != 1:
        return Route(clarify="Which Chicago HVAC license activity, commercial or residential?")
    code = codes[0]
    broad = bool(re.search(r"\b(?:serving|licensed to (?:work|operate) in|including suburbs)\b", q))
    day = datetime.now(ZoneInfo("America/Chicago")).date()
    criteria = [
        "license_status='AAI'",
        f"upper(business_activity) like '%{ACTIVITIES[code].upper()}%'",
        f"license_start_date <= '{day}T00:00:00.000'",
        f"expiration_date >= '{day}T00:00:00.000'",
    ]
    if not broad:
        criteria.extend(("city='CHICAGO'", "state='IL'"))
    where = " AND ".join(criteria)
    area = "all listed addresses" if broad else "Chicago, IL addresses only"
    return LicenseCohort(
        kind="contractors",
        as_of=day,
        activity=code,
        local_only=not broad,
        scope=f"City of Chicago licenses in term on {day}, {ACTIVITIES[code]} ({code}), "
        f"{area}. One row per City account number.",
        calls=_register(CURRENT, where),
        alternatives=_register(HISTORY, where),
    )
