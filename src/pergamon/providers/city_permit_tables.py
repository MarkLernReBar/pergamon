"""Permit tables of cities that name the contractor, for ``permit_contractors``.

Chicago names up to 15 people and firms on one permit, each with a role, and can name the same firm
twice. New York issues a permit again on every renewal, so only the first one counts. In the other
tables one column holds the contractor.

Left out: Dallas stopped naming the contractor in 2026, Los Angeles did so earlier, and the tables
of Honolulu and Gainesville have ended. Orlando's portal refused the reader with HTTP 403.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic import JsonValue

CHICAGO_CONTACTS = 15
_LINE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class City:
    """One table. ``permits``, ``work`` and ``classes`` turn an option into a filter."""

    label: str
    host: str
    table: str
    number: str
    issued: str
    # Empty for Chicago, whose contractors are in many columns.
    contractor: str
    address: tuple[str, ...]
    permits: Mapping[str, str]
    work: Mapping[str, str]
    owner: str
    zip_code: str = ""
    status: str = ""
    kind: str = ""
    description: str = ""
    value: str = ""
    link: str = ""
    classes: Mapping[str, str] = field(default_factory=dict)
    always: str = ""
    note: str = ""
    # Another table for one kind of permit, with the same columns.
    tables: Mapping[str, str] = field(default_factory=dict)

    def dataset(self, permit: str) -> str:
        return self.tables.get(permit, self.table)

    def columns(self) -> list[str]:
        named = (self.contractor, self.zip_code, self.status, self.kind, self.description)
        some = [self.number, self.issued, *named, self.value, self.link, *self.address]
        if not self.contractor:
            some += chicago_columns()
        return [column for column in dict.fromkeys(some) if column]


def chicago_columns() -> list[str]:
    return [
        f"contact_{number}_{part}"
        for number in range(1, CHICAGO_CONTACTS + 1)
        for part in ("type", "name")
    ]


def chicago_role(role: str) -> str | None:
    """The trade of a contractor. None for an owner, an architect or who filed the papers."""
    role = _LINE.sub(" ", role.upper()).strip()
    if "CONTRACT" not in role or "OWNER" in role or "ARCHITECT" in role:
        return None
    for word, trade in (
        ("ELECTRIC", "electrical"),
        ("PLUMB", "plumbing"),
        ("VENTILAT", "mechanical"),
        ("REFRIGERAT", "mechanical"),
        ("ELEVATOR", "elevator"),
        ("ALARM", "alarm"),
        ("SIGN", "sign"),
        ("TENT", "tent"),
    ):
        if word in role:
            return trade
    return "building"


def chicago_contractors(row: Mapping[str, JsonValue]) -> dict[str, set[str]]:
    """Each contractor on one permit once, with its trades."""
    found: dict[str, set[str]] = {}
    for number in range(1, CHICAGO_CONTACTS + 1):
        name = str(row.get(f"contact_{number}_name") or "").strip()
        trade = chicago_role(str(row.get(f"contact_{number}_type") or ""))
        if name and trade:
            found.setdefault(name, set()).add(trade)
    return found


CITIES: dict[str, City] = {
    "chicago": City(
        label="Chicago, Illinois",
        host="data.cityofchicago.org",
        table="ydr8-5enu",
        number="permit_",
        issued="issue_date",
        contractor="",
        address=("street_number", "street_direction", "street_name"),
        # The trade comes from the role of the contractor, not from the kind of permit.
        permits=dict.fromkeys(("building", "electrical", "mechanical", "plumbing"), ""),
        work={
            "new": "permit_type like '%NEW CONSTRUCTION%'",
            "remodel": "permit_type like '%RENOVATION%'",
            "demolition": "permit_type like '%WRECKING%'",
        },
        owner="City of Chicago, Department of Buildings",
        status="permit_status",
        kind="permit_type",
        description="work_description",
        value="reported_cost",
        always="(permit_status is null or permit_status != 'CANCELLED')",
        note="Chicago names several contractors on one permit. Each one is counted once for it, "
        "in its own trade. building covers general and masonry contractors.",
    ),
    "new-york": City(
        label="New York City",
        host="data.cityofnewyork.us",
        table="rbx6-tga4",
        number="work_permit",
        issued="issued_date",
        contractor="applicant_business_name",
        address=("house_no", "street_name", "borough"),
        permits={
            "building": "work_type not in ('Plumbing','Mechanical Systems','Boiler Equipment',"
            "'Sprinklers','Standpipe','Sign','Curb Cut','Antenna','Solar','Green Roof')",
            "mechanical": "work_type in ('Mechanical Systems','Boiler Equipment')",
            "plumbing": "work_type = 'Plumbing'",
        },
        work={"demolition": "work_type = 'Full Demolition'"},
        owner="New York City Department of Buildings",
        zip_code="zip_code",
        status="permit_status",
        kind="work_type",
        description="job_description",
        value="estimated_job_costs",
        always="filing_reason = 'Initial Permit'",
        note="New York gives each kind of work its own permit, so one building can have several. "
        "Renewals are left out. Permits of the older BIS system are in another table.",
    ),
    "new-orleans": City(
        label="New Orleans, Louisiana",
        host="data.nola.gov",
        table="rcm3-fn58",
        number="numstring",
        issued="issuedate",
        contractor="contractors",
        address=("address",),
        permits={
            "building": "type not like 'Electric%' and type not like 'Mechanical%' and type not in "
            "('Change of Address','Construction Loop','Moving Equipment','Lead-Based Paint Form',"
            "'Float','Banner','Change of Use','Small Cell Installation')",
            "electrical": "type like 'Electric%'",
            "mechanical": "type = 'Mechanical HVAC'",
        },
        work={
            "new": "type = 'New Construction'",
            "remodel": "type like 'Renovation%'",
            "demolition": "type like '%Demolition%'",
        },
        owner="City of New Orleans, Department of Safety and Permits",
        status="currentstatus",
        kind="type",
        description="description",
        value="constrval",
        always="currentstatus not like 'VOID%'",
        note="New Orleans often names the licensed person in place of the company. Those permits "
        "are not counted for a company.",
    ),
    "mesa": City(
        label="Mesa, Arizona",
        host="citydata.mesaaz.gov",
        table="dzpk-hxfb",
        number="permit_number",
        issued="issued_date",
        contractor="contractor_name",
        address=("property_address",),
        permits={
            "building": "(type_of_work is null or type_of_work not in "
            "('Electrical','Plumbing','Mechanical'))",
            "electrical": "type_of_work = 'Electrical'",
            "mechanical": "type_of_work = 'Mechanical'",
            "plumbing": "type_of_work = 'Plumbing'",
        },
        work={
            "remodel": "type_of_work = 'Renovations/Remodels'",
            "addition": "type_of_work = 'Additions'",
        },
        owner="City of Mesa, Development Services",
        status="status",
        kind="type_of_work",
        description="description_of_work",
        value="icc_value",
        classes={"residential": "permit_type = 'RES'", "commercial": "permit_type = 'COM'"},
        note="Mesa names a contractor on about half of its permits.",
    ),
    "seattle": City(
        label="Seattle, Washington",
        host="cos-data.seattle.gov",
        table="76t5-zqzr",
        number="permitnum",
        issued="issueddate",
        contractor="contractorcompanyname",
        address=("originaladdress1",),
        permits={"building": "", "electrical": ""},
        work={
            "new": "permittypedesc = 'New'",
            "remodel": "permittypedesc = 'Addition/Alteration'",
            "addition": "permittypedesc = 'Addition/Alteration'",
            "demolition": "permittypemapped = 'Demolition'",
        },
        owner="Seattle Department of Construction and Inspections",
        zip_code="originalzip",
        status="statuscurrent",
        kind="permittypemapped",
        description="description",
        value="estprojectcost",
        link="link",
        classes={
            "residential": "permitclassmapped = 'Residential'",
            "commercial": "permitclassmapped = 'Non-Residential'",
        },
        always="(statuscurrent is null or statuscurrent != 'Withdrawn')",
        note="Seattle names a contractor on most electrical permits but on fewer than one in ten "
        "building permits, so its building list is far from complete.",
        tables={"electrical": "c4tj-daue"},
    ),
    "cook-county-suburbs": City(
        label="Suburbs of Cook County, Illinois",
        host="datacatalog.cookcountyil.gov",
        table="gpmj-6p9q",
        number="permit_number",
        issued="permit_approved_date",
        contractor="contractor",
        address=("address", "city"),
        permits={"building": "project_type = 'Demolition'"},
        work={"demolition": "project_type = 'Demolition'"},
        owner="Cook County Department of Environment and Sustainability",
        zip_code="zip_code",
        status="permit_status",
        kind="project_type",
        description="facility_present",
        always="(permit_status is null or permit_status = 'Approved')",
        note="The county list holds demolition permits outside Chicago and no other building work.",
    ),
}
