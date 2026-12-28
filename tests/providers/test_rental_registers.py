"""The registers of Florida, Nashville, Cleveland, Los Angeles and Chicago."""

from __future__ import annotations

import csv
import io
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError
from test_florida_lodging import licence, lodging_answer

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.rental_managers import RentalManagersAdapter
from pergamon.providers.rental_registers import (
    _CLEVELAND_FIELDS,
    _NASHVILLE_FIELDS,
    CHICAGO,
    LOS_ANGELES,
)

LATER, EARLIER = 4_070_908_800_000, 1_577_836_800_000
EDITED = 1_766_275_200_000


def florida(request: httpx.Request) -> httpx.Response:
    acme = {"kind": "CLCT", "trading": "ACME STAYS", "mail_city": "DESTIN", "mail_state": "FL"}
    rows = [
        *(licence("CND1", "CNDO", "AS HOLDCO LLC", 3, unit=f"UNIT {n}", **acme) for n in (1, 2)),
        licence("CND1", "CNDO", "AS HOLDCO LLC", 3, city="OTHERTON", county="Walton", **acme),
        licence("DWE2", "DWEL", "ACME STAYS LLC", 1, kind="SNGL", phone="8505550100"),
        licence("CND3", "CNDO", "SHORELINE RESORT INC", 80, kind="GRP", trading="SHORELINE"),
        licence("DWE4", "DWEL", "SMITH, JOHN R", 1, kind="SNGL", trading="JOHN SMITH"),
        licence("DWE5", "DWEL", "LAPSED STAYS LLC", 1, kind="SNGL", status="46"),
        licence("NAP6", "NAPT", "ELM OWNER LLC", 200, trading="THE ELMS", mail="ACME MGMT INC"),
        licence("NAP7", "NAPT", "OAK OWNER LLC", 50, trading="THE OAKS", mail="TAX DEPARTMENT"),
        licence("HOT8", "HOTL", "EXAMPLE HOTEL LLC", 120),
    ]
    return lodging_answer(request, rows)


def layer(fields: list[str], rows: list[dict[str, Any]], key: str) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/query"):
            about = {
                "fields": [{"name": name} for name in [key, *fields]],
                "editingInfo": {"dataLastEditDate": EDITED},
            }
            return httpx.Response(200, json=about)
        # One row a page, so that the reader has to ask again.
        at = int(request.url.params["resultOffset"])
        page = [{"attributes": dict.fromkeys(fields) | row} for row in rows[at : at + 1]]
        more = at + 1 < len(rows)
        return httpx.Response(200, json={"features": page, "exceededTransferLimit": more})

    return answer


def permit(number: str, contact: str, **more: Any) -> dict[str, Any]:
    return {
        "Permit__": number,
        "Address": "1 Sample St",
        "ZIP": "37201",
        "Contact": contact,
        "Permit_Owner_Name": "Elm Owner LLC",
        "Date_Issued": EARLIER,
        "Expiration_Date": LATER,
    } | more


NASHVILLE = layer(
    _NASHVILLE_FIELDS,
    [
        permit("A1", "Acme Stays LLC"),
        # Two homes at one address, and one of them listed twice.
        permit("A2", "Acme Stays LLC"),
        permit("A2", "Acme Stays LLC"),
        permit("A3", "Acme Stays LLC", ZIP="37209"),
        permit("A4", "Acme Stays LLC", Expiration_Date=EARLIER),
        permit("A5", "Robert Sample"),
    ],
    "ObjectId",
)


def registration(number: str, address: str, units: int, **more: Any) -> dict[str, Any]:
    return {
        "Record_ID": number,
        "Address_Full": f"{address}, Cleveland, OH, 44102",
        "Units": units,
        "File_Date": EARLIER,
        "Owner_Org_Name": "Elm Owner LLC",
    } | more


CLEVELAND = layer(
    _CLEVELAND_FIELDS,
    [
        registration("R1", "1 Sample Ave", 4, Property_Management_Org_Name="Acme Homes LLC"),
        # The home was registered again with more units.
        registration(
            "R2",
            "1 Sample Ave",
            6,
            File_Date=LATER,
            Property_Management_Org_Name="Acme Homes LLC",
            Property_Management_Phone="(216) 555-0100",
        ),
        registration("R3", "2 Sample Ave", 2, Property_Management_Name="Robert Sample"),
        registration("R4", "3 Sample Ave", 1),
    ],
    "OBJECTID",
)


def socrata(request: httpx.Request) -> httpx.Response:
    if request.url.host == LOS_ANGELES:
        names = (
            "project_number name development_stage address site_cd site_units project_total_units "
            "housing_type in_service_date management_company contact_phone date_stamp"
        ).split()
        site = {
            "project_number": "10-1",
            "name": "Elm Court",
            "development_stage": "In-Service",
            "address": "1 SAMPLE ST  Los Angeles, CA 90001",
            "project_total_units": "40",
            "housing_type": "FAMILY",
            "in_service_date": "2001-01-01T00:00:00.000",
            "management_company": "Acme Homes Inc.",
        }
        rows = [
            site,
            site | {"address": "2 SAMPLE ST CA 90002"},
            site | {"project_number": "10-2", "name": "Oak Court", "site_units": "25"},
            site | {"project_number": "10-3", "development_stage": "Construction"},
        ]
    else:
        assert request.url.host == CHICAGO
        names = (
            "property_name address zip_code community_area property_type phone_number "
            "management_company units"
        ).split()
        flat = {
            "property_name": "Lake Flats",
            "address": "1 W. Sample St.",
            "zip_code": "60640",
            "community_area": "Uptown",
            "management_company": "Acme Homes Inc.",
            "units": "30",
        }
        rows = [flat, flat | {"address": "2 W. Sample St.", "community_area": "Loop"}]
    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(names)
    writer.writerows([row.get(name, "") for name in names] for row in rows)
    return httpx.Response(200, text=text.getvalue(), headers={"content-type": "text/csv"})


ANSWERS = {
    "florida-vacation-rentals": florida,
    "florida-apartments": florida,
    "nashville-short-term-rentals": NASHVILLE,
    "cleveland": CLEVELAND,
    "los-angeles-affordable": socrata,
    "chicago-affordable": socrata,
}


async def ask(
    settings: Settings, capability: str, registry: str, answer: Any = None, **options: Any
) -> dict[str, Any]:
    transport = httpx.MockTransport(answer or ANSWERS[registry])
    http = HttpGateway(settings, transport=transport, resolve_dns=False)
    try:
        result = await call_adapter(
            RentalManagersAdapter(http), f"managers.{capability}", {"registry": registry, **options}
        )
    finally:
        await http.close()
    assert result.source_urls
    data: dict[str, Any] = result.data
    return data


def counts(data: dict[str, Any]) -> list[tuple[str, int, int | None]]:
    return [
        (row["manager"], row["properties_in_register"], row.get("units_in_register"))
        for row in data["managers"]
    ]


async def test_florida_vacation_rentals_are_added_up_by_licence_holder(settings: Settings) -> None:
    data = await ask(settings, "search", "florida-vacation-rentals")
    assert counts(data) == [
        ("SHORELINE RESORT INC", 1, 80),
        ("AS HOLDCO LLC", 3, 3),
        ("ACME STAYS LLC", 1, 1),
    ]
    assert data["managers"][1]["also_named"] == ["ACME STAYS"]
    assert data["managers"][1]["offices"] == ["Destin, FL"]
    assert data["publisher_updated"] == {"hrlodge1-7.csv": "2026-12-21"}
    assert data["counts_are"] == "a floor"
    # The person's name is counted and not shown.
    assert data["left_out"]["private_person"]["units_in_register"] == 1
    assert "SMITH" not in str(data)


async def test_licence_and_size_find_the_managers_and_not_the_resorts(settings: Settings) -> None:
    data = await ask(
        settings, "search", "florida-vacation-rentals", licence="collective", min_units=2
    )
    assert counts(data) == [("AS HOLDCO LLC", 3, 3)]


async def test_a_manager_is_found_by_its_trading_name(settings: Settings) -> None:
    data = await ask(settings, "properties", "florida-vacation-rentals", manager="Acme Stays")
    best = data["candidates"][0]
    assert (best["manager"], best["units_in_register"]) == ("ACME STAYS", 4)
    assert "trading name" in best["name_is"]
    assert {row["registration_id"] for row in data["properties"]} == {"CND1", "DWE2"}
    assert {row["registered_until"] for row in data["properties"]} == {"2099-06-01"}


async def test_only_the_homes_of_a_collective_licence_in_the_place_count(
    settings: Settings,
) -> None:
    data = await ask(settings, "search", "florida-vacation-rentals", place="Walton County")
    assert counts(data) == [("AS HOLDCO LLC", 1, 1)]
    data = await ask(settings, "search", "florida-vacation-rentals", place="Otherton")
    assert counts(data) == [("AS HOLDCO LLC", 1, 1)]
    with pytest.raises(InvalidOptions, match="Nowhere"):
        await ask(settings, "search", "florida-vacation-rentals", place="Nowhere")


async def test_an_apartment_manager_is_read_from_the_mailing_name(settings: Settings) -> None:
    data = await ask(settings, "properties", "florida-apartments", manager="Acme Management")
    best = data["candidates"][0]
    assert (best["manager"], best["units_in_register"]) == ("ACME MGMT INC", 200)
    assert best["name_is"] == "name on the mailing address"
    assert data["properties"][0]["property_name"] == "THE ELMS"
    data = await ask(settings, "search", "florida-apartments")
    assert "TAX DEPARTMENT" not in str(data)


async def test_nashville_counts_permits_and_leaves_out_lapsed_ones(settings: Settings) -> None:
    data = await ask(settings, "search", "nashville-short-term-rentals")
    assert counts(data) == [("Acme Stays LLC", 3, 3)]
    assert "Robert Sample" not in str(data)
    data = await ask(settings, "search", "nashville-short-term-rentals", zip_code="37209")
    assert counts(data) == [("Acme Stays LLC", 1, 1)]
    data = await ask(settings, "search", "nashville-short-term-rentals", role="owner")
    assert counts(data) == [("Elm Owner LLC", 4, 4)]


async def test_cleveland_counts_the_newest_registration_of_a_home(settings: Settings) -> None:
    data = await ask(settings, "properties", "cleveland", manager="Acme Homes")
    assert data["candidates"][0]["units_in_register"] == 6
    row = data["properties"][0]
    assert (row["address"], row["zip_code"]) == ("1 Sample Ave", "44102")
    assert row["registration_id"] == "R2"
    data = await ask(settings, "search", "cleveland", role="owner")
    assert counts(data) == [("Elm Owner LLC", 3, 9)]


async def test_a_los_angeles_project_total_is_counted_once(settings: Settings) -> None:
    data = await ask(settings, "properties", "los-angeles-affordable", manager="Acme Homes")
    # Two sites share a total of 40 units and a third site has its own count of 25.
    assert data["candidates"][0]["units_in_register"] == 65
    assert data["candidates"][0]["properties_in_register"] == 3
    first = next(r for r in data["properties"] if r["address"] == "2 SAMPLE ST")
    assert first["units_are_for"] == "All 2 sites of the project together"


async def test_x8_a_total_of_sites_in_several_places_is_marked(settings: Settings) -> None:
    data = await ask(settings, "search", "los-angeles-affordable", zip_code="90002")
    (row,) = data["managers"]
    assert row["units_in_register"] is None
    assert (row["units_missing_for"], row["units_not_split_for"]) == (1, 1)
    assert "cannot be split by place" in data["note"]


async def test_chicago_filters_on_a_community_area(settings: Settings) -> None:
    data = await ask(settings, "search", "chicago-affordable")
    assert counts(data) == [("Acme Homes Inc.", 2, 60)]
    data = await ask(settings, "search", "chicago-affordable", place="Uptown")
    assert counts(data) == [("Acme Homes Inc.", 1, 30)]
    with pytest.raises(InvalidOptions, match="community area"):
        await ask(settings, "search", "chicago-affordable", place="Springfield")


@pytest.mark.parametrize("registry", list(ANSWERS))
@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, text="<html>Down for maintenance</html>"),
        httpx.Response(200, json={"error": {"code": 400, "message": "Invalid query"}}),
        httpx.Response(200, json=[]),
        httpx.Response(500, text="Error"),
    ],
)
async def test_another_reply_is_an_error(
    settings: Settings, registry: str, answer: httpx.Response
) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(answer.status_code, content=answer.content, headers=answer.headers)

    with pytest.raises(UpstreamError):
        await ask(settings, "search", registry, reply)


async def test_an_empty_or_changed_map_layer_is_an_error(settings: Settings) -> None:
    with pytest.raises(UpstreamError, match="empty register"):
        await ask(settings, "search", "cleveland", layer(_CLEVELAND_FIELDS, [], "OBJECTID"))
    changed = layer(["Permit__"], [permit("A1", "Acme Stays LLC")], "ObjectId")
    with pytest.raises(UpstreamError, match="no longer has"):
        await ask(settings, "search", "nashville-short-term-rentals", changed)


@pytest.mark.parametrize(
    ("registry", "options"),
    [
        ("florida-apartments", {"licence": "collective"}),
        ("cleveland", {"place": "Ohio City"}),
        ("florida-apartments", {"role": "owner"}),
        ("chicago-affordable", {"role": "owner"}),
    ],
)
async def test_options_a_register_cannot_answer_are_refused(
    settings: Settings, registry: str, options: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        await ask(settings, "search", registry, **options)


async def test_x8_sites_without_a_count_are_not_counted_as_known(settings: Settings) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        lines = socrata(request).text.splitlines()
        # A second site of the project that counts its sites, with a blank count.
        blank = next(line for line in lines if line.startswith("10-2")).replace(",25,", ",,")
        text = "\n".join([*lines, blank.replace("1 SAMPLE ST", "9 SAMPLE ST")])
        return httpx.Response(200, text=text, headers={"content-type": "text/csv"})

    data = await ask(settings, "search", "los-angeles-affordable", answer)
    (row,) = data["managers"]
    assert (row["properties_in_register"], row["units_in_register"]) == (4, 65)
    assert row["units_missing_for"] == 1
