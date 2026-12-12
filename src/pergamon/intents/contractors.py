"""Plan a license cohort by City activity, geography and Chicago calendar date."""

from __future__ import annotations

import re
from datetime import date, datetime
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


class LicenseCohort(Route):
    as_of: date
    activity: str
    local_only: bool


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


def interpret(question: str) -> Route | None:
    q = question.casefold()
    if not re.search(r"\bhvac\b|\bheating (?:and |& )?(?:ventilation|cooling)\b", q):
        return None
    if not re.search(
        r"\b(?:operators?|contractors?|business(?:es)?|license[ds]?|companies|firms?)\b", q
    ):
        return None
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
