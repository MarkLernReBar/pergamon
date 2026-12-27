"""HUD housing and the registers of Minneapolis, New Orleans, Bloomington, Philadelphia, Denver."""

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
        rental("L6", "Oak Homes LLC", "", "4"),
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


def philadelphia(request: httpx.Request) -> httpx.Response:
    query = request.url.params["q"]
    assert "legalentitytype" in query
    assert "ownercontact" not in query
    if "count(*)" in query:
        return httpx.Response(200, json={"rows": [{"licences": 5, "units": 9, "counted": 5}]})
    row = dict.fromkeys(registers._PHILADELPHIA_COLUMNS) | {
        "legalname": "ELM OWNER LLC",
        "ownerismanagingagentinphilly": "No",
    }
    rows = [
        row | {"cartodb_id": 1, "licensenum": "1", "numberofunits": 40, "zip": "19103-1234"},
        row | {"cartodb_id": 2, "licensenum": "2", "numberofunits": 2},
    ]
    return httpx.Response(200, json={"rows": rows})


async def test_philadelphia_counts_people_without_asking_for_their_names(
    settings: Settings,
) -> None:
    data = await ask(settings, "search", "philadelphia", philadelphia, role="owner")
    assert counts(data) == [("ELM OWNER LLC", 2, 42)]
    assert data["left_out"]["private_person"]["properties_in_register"] == 5
    listed = await ask(
        settings, "properties", "philadelphia", philadelphia, role="owner", manager="Elm Owner"
    )
    assert listed["properties"][0]["owner_is_its_own_agent"] is False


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
        ("philadelphia", {}),
        ("denver", {}),
        ("hud-multifamily", {"role": "owner"}),
        ("minneapolis", {"zip_code": "55401"}),
        ("bloomington-indiana", {"place": "Downtown"}),
    ],
)
async def test_what_a_register_does_not_hold_is_refused(
    settings: Settings, registry: str, options: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        await ask(settings, "search", registry, hud, **options)
