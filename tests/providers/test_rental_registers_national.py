"""HUD housing and the city registers of Minneapolis, New Orleans, Philadelphia, DC and more."""

from __future__ import annotations

import csv
import io
import re
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from test_rental_registers import LATER, ask, counts, layer

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.providers import rental_registers as registers
from pergamon.providers.rental_registers import _Contact, _firms, _without_contact


def property_(number: str, agent: str | None, units: int, **more: Any) -> dict[str, Any]:
    return {
        "PROPERTY_ID": number,
        "PROPERTY_NAME_TEXT": "Elm Court",
        "PLACED_BASE_CITY_NAME_TEXT": "Sampleton",
        "STD_ST": "TX",
        "STD_ZIP5": "75001",
        "CNTY_NM2KX": "Example   ",
        "TOTAL_UNIT_COUNT": units,
        "MGMT_AGENT_ORG_NAME": agent,
        "MGMT_CONTACT_CITY_NAME": "DALLAS",
        "MGMT_CONTACT_STATE_CODE": "TX",
        "MGMT_CONTACT_MAIN_PHN_NBR": "(214) 555-0100",
        "LOAN_MATURITY_DATE": LATER,
    } | more


ASSISTED = layer(
    registers._HUD_FIELDS,
    [
        property_("1", "Acme Management LLC", 100),
        property_("2", "WRONG TIN", 10),
        property_("3", "Acme Management LLC", 7, STD_ST="OH"),
    ],
    "OBJECTID",
)
INSURED = layer(
    registers._HUD_FIELDS,
    [
        # The same property stands in both layers.
        property_("1", "Acme Management LLC", 100),
        property_("4", "Acme Management LLC", 50, PLACED_BASE_CITY_NAME_TEXT="Otherton"),
        property_("5", "Acme Management LLC", 90, IS_NURSING_HOME_IND="Y"),
    ],
    "OBJECTID",
)


def hud(request: httpx.Request) -> httpx.Response:
    source = ASSISTED if "ASSISTED" in request.url.path else INSURED
    answer: httpx.Response = source(request)
    return answer


def rental(number: str, name: str, email: str, units: str, **more: Any) -> dict[str, Any]:
    return {
        "licenseNumber": number,
        "status": "Active",
        "address": f"{number} SAMPLE ST",
        "ownerName": "Elm Owner LLC",
        "applicantName": name,
        "applicantCity": "MINNEAPOLIS",
        "applicantState": "MN",
        "applicantPhone": "6125550100",
        "applicantEmail": email,
        "licensedUnits": units,
        "issueDate": "2026-01-01 00:00:00",
        "neighborhoodDesc": "Elm Park",
        "communityDesc": "Northeast",
        "tier": "Tier 2",
    } | more


MINNEAPOLIS = layer(
    registers._MINNEAPOLIS_FIELDS,
    [
        rental("L1", "Robert Sample", "robert@acme-homes.example", "30"),
        rental("L2", "Mary Sample", "mary@acme-homes.example", "20"),
        rental("L3", "Mary Sample", "m@acme-homes.example", "5", applicantPhone="6125550199"),
        # One home and a work address do not make an employer a manager.
        rental("L4", "John Sample", "john@bank.example", "1"),
        rental("L5", "John Sample", "john@gmail.com", "2"),
        rental("L6", "Oak Homes LLC", "", "4", communityDesc="Phillips"),
    ],
    "OBJECTID",
)


def socrata(rows: list[dict[str, str]]) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        if "/api/views/" in request.url.path:
            return httpx.Response(200, json={"rowsUpdatedAt": 1_766_275_200})
        asked = re.search(r"select (.*?) (?:where|order|limit)", request.url.params["$query"])
        names = asked[1].split(", ") if asked else []
        text = io.StringIO()
        writer = csv.DictWriter(text, names, quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(rows)
        return httpx.Response(200, text=text.getvalue(), headers={"content-type": "text/csv"})

    return answer


def licence(number: str, email: str, **more: str) -> dict[str, str]:
    return {
        "license_number": number,
        "address": "1 Sample St",
        "license_type": "Short Term Rental Commercial Owner",
        "expiration_date": "2099-01-01T00:00:00.000",
        "issue_date": "2026-01-01T00:00:00.000",
        "bedroom_limit": "3",
        "operator_name": "Robert Sample",
        "operator_email": email,
        "operator_phone": "5045550100",
        "license_holder_name": "Elm Owner LLC",
        "link": "https://onestopapp.nola.gov/Redirect.aspx?SearchString=ABC123",
    } | more


def permit(number: str, kind: str, name: str, **more: str) -> dict[str, str]:
    return {
        "permit_num": number,
        "property_address": "1 Sample St",
        "property_type": "Apartment",
        "status": "Issued",
        "expiredate": "2099-01-01T00:00:00.000",
        "contact_type": kind,
        "contact_name": name,
        "contact_city": "BLOOMINGTON",
        "contact_state": "IN",
        "buildings": "1",
        "units": "12",
    } | more


async def test_hud_counts_a_property_of_both_layers_once(settings: Settings) -> None:
    data = await ask(settings, "search", "hud-multifamily", hud, place="Texas")
    assert counts(data) == [("Acme Management LLC", 2, 150)]
    assert data["managers"][0]["offices"] == ["Dallas, TX"]
    assert data["left_out"]["care_home_or_hospital"]["properties_in_register"] == 1
    assert data["left_out"]["no_name"]["units_in_register"] == 10
    assert counts(await ask(settings, "search", "hud-multifamily", hud)) == [
        ("Acme Management LLC", 3, 157)
    ]


@pytest.mark.parametrize(("place", "units"), [("Otherton TX", 50), ("Example County, Texas", 150)])
async def test_hud_finds_a_city_or_county_with_its_state(
    settings: Settings, place: str, units: int
) -> None:
    data = await ask(settings, "search", "hud-multifamily", hud, place=place)
    assert data["managers"][0]["units_in_register"] == units


async def test_hud_lists_properties_and_refuses_a_city_without_state(settings: Settings) -> None:
    data = await ask(
        settings, "properties", "hud-multifamily", hud, manager="Acme Management", place="Ohio"
    )
    assert data["properties"][0]["registration_id"] == "3"
    assert data["properties"][0]["loan_matures"] == "2099-01-01"
    with pytest.raises(InvalidOptions, match="state"):
        await ask(settings, "search", "hud-multifamily", hud, place="Sampleton")


async def test_minneapolis_reads_the_company_from_the_email(settings: Settings) -> None:
    data = await ask(settings, "search", "minneapolis", MINNEAPOLIS)
    assert counts(data) == [("acme-homes.example", 3, 55), ("Oak Homes LLC", 1, 4)]
    # The number of one employee stays out. The number that two of them share is the office.
    assert data["managers"][0]["phones"] == ["612-555-0100"]
    assert data["left_out"]["private_person"]["properties_in_register"] == 2
    assert "Sample" not in str(data["managers"])
    owners = await ask(settings, "search", "minneapolis", MINNEAPOLIS, role="owner")
    assert counts(owners) == [("Elm Owner LLC", 6, 62)]


async def test_minneapolis_finds_a_community_or_neighborhood(settings: Settings) -> None:
    for place, found in (("Northeast", 3), ("elm park", 3), ("Phillips", 1)):
        data = await ask(settings, "search", "minneapolis", MINNEAPOLIS, place=place)
        assert data["managers"][0]["properties_in_register"] == found
    with pytest.raises(InvalidOptions, match="neighborhood"):
        await ask(settings, "search", "minneapolis", MINNEAPOLIS, place="Springfield")


async def test_minneapolis_shows_owner_manager_and_tier_of_a_home(settings: Settings) -> None:
    managed = await ask(
        settings, "properties", "minneapolis", MINNEAPOLIS, manager="acme-homes.example"
    )
    first = managed["properties"][0]
    assert (first["owner"], first["tier"], first["community"]) == (
        "Elm Owner LLC",
        "Tier 2",
        "Northeast",
    )
    owned = await ask(
        settings, "properties", "minneapolis", MINNEAPOLIS, role="owner", manager="Elm Owner"
    )
    by_licence = {row["registration_id"]: row for row in owned["properties"]}
    assert by_licence["L1"]["managed_by"] == "acme-homes.example"
    # A private contact is not shown as a manager.
    assert "managed_by" not in by_licence["L5"]
    assert "Sample" not in str(owned["candidates"])


async def test_new_orleans_names_the_owner_and_counts_a_renewal_once(settings: Settings) -> None:
    old = licence("N1", "a@acmestays.example", expiration_date="2020-01-01T00:00:00.000")
    rows = [
        licence("N1", "a@acmestays.example"),
        old,
        licence("N2", "robert@gmail.com", license_holder_name="Robert Sample"),
    ]
    data = await ask(
        settings, "search", "new-orleans-short-term-rentals", socrata(rows), role="owner"
    )
    assert counts(data) == [("Elm Owner LLC", 1, 1)]
    assert "registration_ran_out" not in data["left_out"]
    assert data["left_out"]["private_person"]["properties_in_register"] == 1
    listed = await ask(
        settings,
        "properties",
        "new-orleans-short-term-rentals",
        socrata(rows),
        role="owner",
        manager="Elm Owner",
        place="NOLA",
    )
    assert listed["properties"][0]["record_url"].endswith("SearchString=ABC123")


async def test_new_orleans_leaves_out_lapsed_licences(settings: Settings) -> None:
    rows = [
        *(licence(f"N{n}", "a@acmestays.example", operator_name="Acme Stays") for n in range(3)),
        licence("N4", "a@acmestays.example", expiration_date="2020-01-01T00:00:00.000"),
        licence("N5", "a@acmestays.example", license_type="Short Term Rental Operator"),
        licence("N6", "robert@gmail.com"),
    ]
    data = await ask(settings, "search", "new-orleans-short-term-rentals", socrata(rows))
    assert counts(data) == [("Acme Stays", 3, 3)]
    assert data["left_out"]["registration_ran_out"]["properties_in_register"] == 1


async def test_bloomington_names_the_agent_without_its_employee(settings: Settings) -> None:
    rows = [
        permit("P1", "Owner", "Elm Owner LLC"),
        permit("P1", "Agent", "Acme Rentals LLC Robert Sample"),
        permit("P2", "Owner", "Elm Owner LLC"),
        permit("P3", "Agent", "Acme Rentals LLC", status="Void"),
    ]
    data = await ask(settings, "search", "bloomington-indiana", socrata(rows))
    assert counts(data) == [("Acme Rentals LLC", 1, 12)]
    assert data["left_out"]["no_name"]["properties_in_register"] == 1
    owners = await ask(settings, "search", "bloomington-indiana", socrata(rows), role="owner")
    assert counts(owners) == [("Elm Owner LLC", 2, 24)]


def rented(number: str, units: int, **more: str) -> dict[str, str]:
    return {
        "licensenum": number,
        "address": f"{number} SAMPLE ST",
        "zip": "19103-1234",
        "numberofunits": f"{units}.0000000000",
        "legalname": "ELM OWNER LLC",
        "business_name": "ELM OWNER LLC",
        "opa_owner": "EXAMPLE HOUSING AUTHORITY",
        "ownerismanagingagentinphilly": "No",
    } | more


def philadelphia(request: httpx.Request) -> httpx.Response:
    query = request.url.params["q"]
    assert "legalentitytype" in query
    assert "ownercontact" not in query
    columns, rows = registers._PHILADELPHIA_COLUMNS, []
    if "count(*)" in query:
        columns = registers._PHILADELPHIA_COUNTS
        rows = [{"zip": "19103", "licences": "5", "units": "9.0000000000"}]
    elif "is distinct from 'Company'" in query:
        assert "'' as legalname" in query
        assert "'' as opa_owner" in query
        rows = [
            rented("7", 2, legalname="", opa_owner="", business_name="(C/O Acme Realty Inc)"),
            rented("8", 1, legalname="", opa_owner="", business_name="(AGT: ROBERT SAMPLE)"),
        ]
    else:
        rows = [
            rented("1", 40),
            rented("2", 2, ownerismanagingagentinphilly="Yes", zip="19104"),
            rented("3", 8, business_name="ELM OWNER LLC (AGT: ACME REALTY INC)"),
        ]
    text = io.StringIO()
    writer = csv.DictWriter(text, columns, restval="")
    writer.writeheader()
    writer.writerows(rows)
    return httpx.Response(200, text=text.getvalue())


async def test_philadelphia_counts_people_without_asking_for_their_names(
    settings: Settings,
) -> None:
    data = await ask(settings, "search", "philadelphia", philadelphia, role="owner")
    assert counts(data) == [("ELM OWNER LLC", 3, 50)]
    # The owner in the tax records is no other name of the licence holder.
    assert "also_named" not in data["managers"][0]
    assert data["left_out"]["private_person"]["properties_in_register"] == 5
    listed = await ask(
        settings, "properties", "philadelphia", philadelphia, role="owner", manager="Elm Owner"
    )
    assert listed["properties"][0]["owner_is_its_own_agent"] is False
    assert listed["properties"][0]["owner_on_tax_roll"] == "EXAMPLE HOUSING AUTHORITY"
    part = await ask(
        settings, "search", "philadelphia", philadelphia, role="owner", zip_code="19104"
    )
    assert counts(part) == [("ELM OWNER LLC", 1, 2)]
    assert (
        "private_person" not in part["left_out"]
        or not part["left_out"]["private_person"]["properties_in_register"]
    )


async def test_philadelphia_shows_only_the_managers_that_the_licence_names(
    settings: Settings,
) -> None:
    data = await ask(settings, "search", "philadelphia", philadelphia, place="Philly")
    # The owner of licence 1 has an agent whom the city does not publish.
    assert sorted(counts(data)) == [("ACME REALTY INC", 2, 10), ("ELM OWNER LLC", 1, 2)]
    assert data["left_out"]["agent_not_published"]["units_in_register"] == 40
    assert data["left_out"]["private_person"]["properties_in_register"] == 4
    assert "SAMPLE" not in str(data["managers"])
    held = await ask(
        settings, "properties", "philadelphia", philadelphia, manager="Acme Realty", limit=1
    )
    assert held["properties"][0]["owner"] == "ELM OWNER LLC"


async def test_the_tax_roll_finds_the_homes_of_a_public_owner(settings: Settings) -> None:
    data = await ask(
        settings,
        "properties",
        "philadelphia",
        philadelphia,
        role="owner",
        manager="Example Housing Authority",
    )
    assert data["candidates"][0]["name_is"] == "owner on the city's tax roll"
    assert data["candidates"][0]["properties_in_register"] == 3


async def test_a_cut_off_table_of_philadelphia_is_an_error(settings: Settings) -> None:
    head = ",".join(registers._PHILADELPHIA_COLUMNS)
    with pytest.raises(UpstreamError, match="to the end"):
        await ask(
            settings,
            "search",
            "philadelphia",
            lambda _: httpx.Response(200, text=f"{head}\n1 SAMPLE ST,191"),
        )


def licensed(number: str, holder: str, kind: str, agent: str = "", **more: Any) -> dict[str, Any]:
    return {
        "CUSTOMERNUMBER": number,
        "BUSINESSACTIVITY": "One Family Rental",
        "ENTITYNAME": holder,
        "ENTITYTYPE": kind,
        "AGENTENTITY": agent,
        "PREMISEADDRESS": f"{number}00 SAMPLE ST NW, Washington, DC, 20001, USA",
        "WARD": "Ward 2",
        "INITIALISSUEDATE": LATER,
        "LICENSEENDDATE": LATER,
        "DATAREFRESHEDON": 1_766_275_200_000,
    } | more


PRIVATE, COMPANY = "Sole Proprietorship", "Domestic Limited Liability Company"
WASHINGTON = layer(
    registers._WASHINGTON_FIELDS,
    [
        # A private owner whose licence is in care of the manager.
        licensed("1", "Acme Homes Realty", PRIVATE, "Northwest Registered Agent Service Inc."),
        licensed("2", "Elm Owner LLC", COMPANY, "ACME HOMES REALTY; Robert Sample"),
        licensed("3", "Elm Owner LLC", COMPANY, "C T CORPORATION SYSTEM", WARD="7"),
        licensed("4", "", PRIVATE, "Robert Sample"),
        licensed("5", "500 Sample St Rental", PRIVATE),
    ],
    "OBJECTID",
)


async def test_washington_takes_the_company_in_care_or_the_agent_as_manager(
    settings: Settings,
) -> None:
    data = await ask(settings, "search", "washington-dc", WASHINGTON, place="DC")
    assert counts(data) == [("ACME HOMES REALTY", 2, None)]
    assert data["left_out"]["private_person"]["properties_in_register"] == 1
    # A filing service and a company named like the home manage nothing.
    assert data["left_out"]["no_name"]["properties_in_register"] == 2
    assert data["publisher_updated"] == {"DCRA_Basic_Business_Licenses": "2025-12-21"}
    held = await ask(
        settings, "properties", "washington-dc", WASHINGTON, manager="Acme Homes Realty"
    )
    second = next(row for row in held["properties"] if row["registration_id"] == "2")
    assert (second["owner"], second["registered_agent"]) == ("Elm Owner LLC", "ACME HOMES REALTY")
    assert (second["zip_code"], second["ward"]) == ("20001", "Ward 2")
    assert "Robert" not in str(held)


async def test_washington_names_companies_as_owners_and_never_the_manager(
    settings: Settings,
) -> None:
    data = await ask(settings, "search", "washington-dc", WASHINGTON, role="owner")
    assert counts(data) == [("Elm Owner LLC", 2, None)]
    assert data["left_out"]["private_person"]["properties_in_register"] == 3
    part = await ask(settings, "search", "washington-dc", WASHINGTON, role="owner", place="Ward 7")
    assert counts(part) == [("Elm Owner LLC", 1, None)]
    with pytest.raises(InvalidOptions, match="ward"):
        await ask(settings, "search", "washington-dc", WASHINGTON, place="Uptown")


async def test_denver_counts_each_address_of_a_licence(settings: Settings) -> None:
    row = {
        "LICENSE_NUM": "D1",
        "LICENSE_STATUS": "License Issued - Active",
        "ENTITY_NAME": "Elm Owner LLC",
        "ZIP": 80205,
    }
    rows = [
        row | {"ADDRESS": "1 SAMPLE ST"},
        row | {"ADDRESS": "2 SAMPLE ST"},
        row | {"ADDRESS": "3 SAMPLE ST", "LICENSE_NUM": "D2", "LICENSE_STATUS": "Delinquent"},
    ]
    answer = layer(registers._DENVER_FIELDS, rows, "OBJECTID")
    data = await ask(settings, "search", "denver", answer, role="owner", sort="properties")
    assert counts(data) == [("Elm Owner LLC", 2, None)]


def test_an_employer_with_one_home_is_no_manager() -> None:
    one = _Contact("Robert Sample", "r@acme.example", "2125550100", 1)
    assert _firms([one, one]) == {}
    assert _firms([one._replace(units=10)])["acme.example"].name == "acme.example"
    assert _firms([one._replace(name="ACME (Robert)")] * 3)["acme.example"].name == "ACME"


@pytest.mark.parametrize(
    ("written", "company"),
    [
        ("Acme Rentals LLC Robert Sample", "Acme Rentals LLC"),
        ("Acme Apartments-Elm Rentals", "Acme Apartments-Elm Rentals"),
        ("Robert Sample", "Robert Sample"),
    ],
)
def test_a_contact_behind_a_company_is_cut_off(written: str, company: str) -> None:
    assert _without_contact(written) == company


@pytest.mark.parametrize(
    ("registry", "role"),
    [
        ("hud-multifamily", "manager"),
        ("minneapolis", "manager"),
        ("new-orleans-short-term-rentals", "manager"),
        ("bloomington-indiana", "manager"),
        ("philadelphia", "owner"),
        ("washington-dc", "manager"),
        ("denver", "owner"),
    ],
)
@pytest.mark.parametrize("body", ["<html>Sorry</html>", "[]", "{}"])
async def test_a_foreign_reply_is_an_error(
    settings: Settings, registry: str, role: str, body: str
) -> None:
    with pytest.raises(UpstreamError):
        await ask(settings, "search", registry, lambda _: httpx.Response(200, text=body), role=role)


@pytest.mark.parametrize(
    ("registry", "options"),
    [
        ("philadelphia", {"place": "Fishtown"}),
        ("denver", {}),
        ("hud-multifamily", {"role": "owner"}),
        ("minneapolis", {"zip_code": "55401"}),
        ("new-orleans-short-term-rentals", {"zip_code": "70130"}),
        ("bloomington-indiana", {"place": "Downtown"}),
    ],
)
async def test_what_a_register_does_not_hold_is_refused(
    settings: Settings, registry: str, options: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        await ask(settings, "search", registry, hud, **options)
