from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import rental_managers
from pergamon.providers.rental_managers import RentalManagersAdapter, _key, _kind

Table = list[list[object]]
Answer = Callable[[str, str], Table]

CONTACTS: Table = [
    ["1", "Acme Heights Management LLC", "false"],
    ["2", "ACME HEIGHTS MGMT.", "false"],
    ["3", "Birchline Residential Inc", "false"],
    # Two agents of one company on one registration count once.
    ["3", "BIRCHLINE RESIDENTIAL", "false"],
    ["4", "", ""],
    ["5", "N/A", "false"],
    ["6", "Acme Heights Management LLC", "false"],
    ["7", "ROBERT E. SAMPLE", "false"],
    ["8", "Zorvath Qellin", "true"],
]
# Registration, properties, units, properties with a count, rooms.
BUILDINGS: Table = [
    ["1", 1, 40, 1, 0],
    ["2", 3, 6, 3, 0],
    ["3", 1, 90, 1, 12],
    ["4", 1, 8, 1, 0],
    ["5", 1, 3, 1, 0],
    ["6", 1, 500, 1, 0],
    ["7", 1, 5, 1, 0],
    ["8", 1, 7, 1, 0],
    ["9", 1, 4, 1, 0],
]
BUILDING_ROWS: Table = [
    ["1", "101", "BROOKLYN", "10", "EXAMPLE STREET", "11201", 40, 0, 6, "NEW LAW TENEMENT "],
    ["2", "202", "BROOKLYN", "20", "SAMPLE AVENUE", "11201", 3, 0, 2, "GP GARDEN"],
    ["2", "201", "BROOKLYN", "18", "SAMPLE AVENUE", "11201", 2, 0, 2, "GP GARDEN"],
    [
        "3",
        "301",
        "BROOKLYN",
        "30",
        "SAMPLE AVENUE",
        "11201",
        90,
        12,
        9,
        "HEREAFTER ERECTED CLASS A",
    ],
    ["2", "203", "BROOKLYN", "22", "SAMPLE AVENUE", "11201", 1, 0, 2, "GP GARDEN"],
]


def new_york(table: str, query: str) -> Table:
    if table == "feu5-w2e2":
        return CONTACTS
    if table == "tesw-yqqr":
        if "max(registrationenddate)" in query:
            return [["1", "2099-09-01T00:00:00.000"], ["2", "2099-09-01T00:00:00.000"]]
        return [[number] for number in "12345789"]
    if "count(*)" in query:
        return BUILDINGS
    wanted = re.findall(r"\d+", query.split("registrationid in (")[1].split(")")[0])
    return [row for row in BUILDING_ROWS if row[0] in wanted]


def oregon_row(name: str, prop: str, city: str, units: object, **more: str) -> list[object]:
    row = {
        "location_name": "",
        "address": f"1 {prop} Way",
        "zip_code": "97000",
        "county": "Lane",
        "scattered_single_site": "Single Site",
        "status": "Active",
        "property_type": "Multi-Family Residential Rental",
        "year_built": "1999",
        "owner_type": "Non-Profit",
        **more,
    }
    return [
        name,
        prop,
        row["location_name"],
        row["address"],
        city,
        row["zip_code"],
        row["county"],
        *(row[key] for key in ("scattered_single_site", "status", "property_type")),
        row["year_built"],
        row["owner_type"],
        units,
    ]


OREGON: Table = [
    oregon_row("Fernhollow Management, Inc. (Exampleville)", "Alder", "Exampleville", 30),
    oregon_row("FERNHOLLOW MANAGEMENT CORP.", "BIRCH", "EXAMPLEVILLE", 20, county="LANE"),
    # The same property listed twice.
    oregon_row("Fernhollow Management, Inc. (Exampleville)", "Alder", "Exampleville", 30),
    oregon_row(
        "Stonebrook Housing Authority",
        "Cedar Homes",
        "Exampleville",
        100,
        scattered_single_site="Scattered",
        address="1 First Street",
        location_name="Cedar Homes_1",
    ),
    oregon_row(
        "Stonebrook Housing Authority",
        "Cedar Homes",
        "Otherton",
        100,
        scattered_single_site="Scattered",
        address="2 Second Street",
        location_name="Cedar Homes_2",
        county="Linn",
    ),
    oregon_row("Fernhollow Management Inc", "Dogwood", "Otherton", 77, status="In Development"),
    oregon_row("", "Elm", "Otherton", 12, county="Linn"),
    oregon_row("SAMPLE, PATRICIA", "Fir", "Otherton", 9, county="Linn"),
]

SEATTLE_NAMES: Table = [
    ["Harbor O'Example LLC , Harbor O'Example LLC", 2, 60, 2],
    ["Harbor O'Example , Jane Q Sample", 1, 2, 1],
    ["Zorvath Qellin", 4, 9, 4],
    ["Property Manager", 1, 5, 1],
    ["", 1, 1, 1],
    ["Quietwater Rentals , Quietwater Rentals", 1, 0, 0],
]
SEATTLE_ROWS: Table = [
    [
        "001-1",
        "The Example",
        58,
        "1 EXAMPLE AVE",
        "98101",
        "2025-01-02",
        "2099-01-02",
        "Harbor O'Example LLC , Harbor O'Example LLC",
        "https://services.seattle.gov/portal/x?altId=001-1",
    ],
    [
        "001-2",
        "Sample family rental",
        2,
        "2 EXAMPLE AVE",
        "98101",
        "2025-01-02",
        "2099-01-02",
        "Harbor O'Example , Jane Q Sample",
        "",
    ],
]


def seattle(table: str, query: str) -> Table:
    return SEATTLE_NAMES if "group by" in query else SEATTLE_ROWS


def columns_of(query: str) -> list[str]:
    """The names that a real portal puts in the first line."""
    chosen = re.split(r" (?:where|order by) ", query.removeprefix("select "))[0]
    parts = re.split(r", (?![^()]*\))", re.sub(r"case\([^)]*\)", "case", chosen))
    return [part.rpartition(" as ")[2] for part in parts]


class Publisher:
    def __init__(self, settings: Settings, answer: Answer) -> None:
        self.asked: list[tuple[str, str]] = []
        self.answer = answer
        self.http = HttpGateway(
            settings, transport=httpx.MockTransport(self.reply), resolve_dns=False
        )
        self.adapter = RentalManagersAdapter(self.http)

    def reply(self, request: httpx.Request) -> httpx.Response:
        query = request.url.params["$query"]
        table = request.url.path.rpartition("/")[2].removesuffix(".csv")
        self.asked.append((table, query))
        text = io.StringIO()
        csv.writer(text, quoting=csv.QUOTE_ALL).writerows(
            [columns_of(query), *self.answer(table, query)]
        )
        stamp = {"X-SODA2-Truth-Last-Modified": "Tue, 01 Dec 2026 05:00:00 GMT"}
        return httpx.Response(200, text=text.getvalue(), headers=stamp)

    async def ask(self, capability: str, **options: object) -> Any:
        return await call_adapter(self.adapter, capability, options)

    def queries(self, table: str) -> list[str]:
        return [query for name, query in self.asked if name == table]


@pytest.fixture
def city(settings: Settings) -> Publisher:
    return Publisher(settings, new_york)


@pytest.fixture
def state(settings: Settings) -> Publisher:
    return Publisher(settings, lambda table, query: OREGON)


@pytest.fixture
def harbor(settings: Settings) -> Publisher:
    return Publisher(settings, seattle)


async def test_new_york_managers_are_ranked_by_joined_units(city: Publisher) -> None:
    result = await city.ask("managers.search", registry="new-york-city")

    assert [
        (row["rank"], row["manager"], row["properties_in_register"], row["units_in_register"])
        for row in result.data["managers"]
    ] == [
        (1, "BIRCHLINE RESIDENTIAL", 1, 90),
        (2, "Acme Heights Management LLC", 4, 46),
    ]
    assert result.data["managers"][0]["rooms_in_register"] == 12
    assert [name["name"] for name in result.data["managers"][1]["listed_as"]] == [
        "Acme Heights Management LLC",
        "ACME HEIGHTS MGMT.",
    ]
    assert result.data["counts_are"] == "a floor"
    assert "never a company total" in result.data["note"]
    assert result.data["publisher_updated"]["feu5-w2e2"] == "2026-12-01"
    assert result.page.total == 2 and result.page.next_cursor is None
    assert {item.name for item in result.primitives} == {
        "BIRCHLINE RESIDENTIAL",
        "Acme Heights Management LLC",
    }

    left_out = result.data["left_out"]
    units = {name: facts["units_in_register"] for name, facts in left_out.items()}
    assert units == {"private_person": 20, "no_name": 7, "registration_ran_out": 500}
    counted = sum(row["units_in_register"] for row in result.data["managers"])
    assert counted + sum(units.values()) == sum(int(str(row[2])) for row in BUILDINGS)
    for person in ("SAMPLE", "Zorvath"):
        assert person not in str(result.data)


async def test_new_york_asks_the_publisher_to_add_up_the_units(city: Publisher) -> None:
    result = await city.ask(
        "managers.search", registry="new-york-city", place="the Bronx", zip_code="10451"
    )
    (query,) = city.queries("kj4p-ruqc")
    assert "sum(legalclassa) as units" in query and "group by registrationid" in query
    assert "managementprogram != 'NYCHA'" in query
    assert "boro = 'BRONX' and zip = '10451'" in query
    assert "type in ('Agent')" in city.queries("feu5-w2e2")[0]
    assert "registrationenddate >= '" in city.queries("tesw-yqqr")[0]
    assert all(
        url.startswith("https://data.cityofnewyork.us/resource/") for url in result.source_urls
    )


async def test_owner_role_reads_corporate_owners(city: Publisher) -> None:
    result = await city.ask("managers.search", registry="new-york-city", role="owner")
    assert "'CorporateOwner', 'IndividualOwner'" in city.queries("feu5-w2e2")[0]
    assert "corporate owner" in result.data["role_means"]


async def test_minimum_maximum_sort_and_pages(city: Publisher) -> None:
    async def names(**options: object) -> list[str]:
        result = await city.ask("managers.search", registry="new-york-city", **options)
        return [row["manager"] for row in result.data["managers"]]

    acme, birch = "Acme Heights Management LLC", "BIRCHLINE RESIDENTIAL"
    assert await names(min_units=50) == [birch]
    assert await names(max_units=50) == [acme]
    assert await names(min_properties=2) == [acme]
    assert await names(max_properties=1) == [birch]
    assert await names(sort="properties") == [acme, birch]
    first = await city.ask("managers.search", registry="new-york-city", limit=1)
    assert first.page.next_cursor == "1"
    second = await city.ask("managers.search", registry="new-york-city", limit=1, offset=1)
    assert second.data["managers"][0]["rank"] == 2
    # The large tables are read once.
    assert len(city.asked) == 3


async def test_new_york_properties_of_one_manager(city: Publisher) -> None:
    result = await city.ask(
        "managers.properties", registry="new-york-city", manager="acme heights mgt", limit=2
    )
    (candidate,) = result.data["candidates"]
    assert candidate["match"] == "same name"
    assert (candidate["properties_in_register"], candidate["units_in_register"]) == (4, 46)
    assert result.data["properties"][0] == {
        "manager": "Acme Heights Management LLC",
        "address": "10 EXAMPLE STREET",
        "borough": "Brooklyn",
        "zip_code": "11201",
        "units": 40,
        "floors": 6,
        "building_class": "NEW LAW TENEMENT",
        "registered_until": "2099-09-01",
        "building_id": "101",
        "registration_id": "1",
    }
    assert result.data["properties"][1]["building_id"] == "202"
    assert (result.page.total, result.page.next_cursor) == (4, "2")

    rest = await city.ask(
        "managers.properties",
        registry="new-york-city",
        manager="acme heights mgt",
        limit=2,
        offset=2,
    )
    assert [row["building_id"] for row in rest.data["properties"]] == ["201", "203"]
    assert rest.page.next_cursor is None
    # Only the registrations on this page are asked for.
    assert "registrationid in (2)" in city.queries("kj4p-ruqc")[-1]


async def test_names_that_only_hold_the_words_are_candidates(city: Publisher) -> None:
    result = await city.ask("managers.properties", registry="new-york-city", manager="Birchline")
    assert result.data["candidates"][0]["match"] == "name holds these words"
    assert result.data["properties"][0]["rooms"] == 12

    private = await city.ask("managers.properties", registry="new-york-city", manager="Sample")
    assert private.data["candidates"] == [] and private.data["properties"] == []
    assert private.data["private_names_left_out"] == 1
    assert "It may still manage" in private.data["note"]


async def test_a_name_that_fits_too_many_managers_is_refused(settings: Settings) -> None:
    many: Table = [[f"Example{n} Realty , Example{n} Realty", 1, 1, 1] for n in range(30)]
    publisher = Publisher(settings, lambda table, query: many)
    with pytest.raises(InvalidOptions, match="fits 30 managers"):
        await publisher.ask("managers.properties", registry="seattle", manager="Realty")


async def test_oregon_counts_a_repeated_project_total_once(state: Publisher) -> None:
    result = await state.ask("managers.search", registry="oregon")
    assert [
        (row["manager"], row["properties_in_register"], row["units_in_register"])
        for row in result.data["managers"]
    ] == [
        ("Stonebrook Housing Authority", 2, 100),
        ("Fernhollow Management, Inc. (Exampleville)", 2, 50),
    ]
    units = {k: v["units_in_register"] for k, v in result.data["left_out"].items()}
    assert units == {"private_person": 9, "no_name": 12, "not_finished": 77}
    assert "PATRICIA" not in str(result.data)


async def test_oregon_does_not_split_a_project_over_places(state: Publisher) -> None:
    result = await state.ask("managers.search", registry="oregon", place="Linn County")
    (row,) = result.data["managers"]
    assert row["properties_in_register"] == 1
    assert row["units_in_register"] is None and row["units_missing_for"] == 1
    none = await state.ask(
        "managers.search", registry="oregon", place="Linn County", max_units=1_000
    )
    assert none.data["managers"] == []

    town = await state.ask("managers.search", registry="oregon", place="exampleville")
    assert town.data["managers"][0]["units_in_register"] == 50
    assert (await state.ask("managers.search", registry="oregon", place="Oregon")).page.total == 2
    empty = await state.ask("managers.search", registry="oregon", zip_code="97999")
    assert empty.data["managers"] == []
    with pytest.raises(InvalidOptions, match="city or county"):
        await state.ask("managers.search", registry="oregon", place="Nowhere")


async def test_oregon_properties(state: Publisher) -> None:
    result = await state.ask(
        "managers.properties", registry="oregon", manager="Stonebrook Housing Authority"
    )
    first, second = result.data["properties"]
    assert first["address"] == "1 First Street" and second["city"] == "Otherton"
    assert first["units"] == 100 and first["year_built"] == 1999
    assert first["units_are_for"] == "All 2 sites of Cedar Homes together"
    assert result.data["candidates"][0]["units_in_register"] == 100


async def test_seattle_tells_companies_from_people(harbor: Publisher) -> None:
    result = await harbor.ask("managers.search", registry="seattle", zip_code="98101")
    rows = result.data["managers"]
    assert [(row["manager"], row["units_in_register"]) for row in rows] == [
        ("Harbor O'Example LLC", 62),
        ("Quietwater Rentals", None),
    ]
    assert rows[1]["units_missing_for"] == 1
    assert "starts_with(originalzip, '98101')" in harbor.asked[0][1]
    assert "can also be the owner" in result.data["role_means"]
    for person in ("Jane", "Zorvath"):
        assert person not in str(result.data)


async def test_seattle_properties_hide_the_names_of_small_rentals(harbor: Publisher) -> None:
    result = await harbor.ask(
        "managers.properties", registry="seattle", manager="Harbor O'Example", limit=2
    )
    large, small = result.data["properties"]
    assert large["property_name"] == "The Example"
    assert large["record_url"].endswith("altId=001-1")
    assert "property_name" not in small and small["manager"] == "Harbor O'Example LLC"
    assert "Jane" not in str(result.data)
    assert "'Harbor O''Example LLC , Harbor O''Example LLC'" in harbor.asked[-1][1]
    assert (result.page.total, result.page.next_cursor) == (3, "2")


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("Acme Heights Management", "company"),
        ("ROBERT SAMPLE REALTY", "company"),
        ("ROBERT SAMPLE LLC", "company"),
        ("DAVID EXAMPLE MANAGMENT", "company"),
        ("Example Property Trust", "company"),
        ("Norris & Example", "unclear"),
        ("Zorvath Qellin", "unclear"),
        ("Estate of Zorvath Qellin", "person"),
        ("ZORVATH QELLIN ESTATE", "person"),
        ("Example Community Living", "company"),
        ("Quietwater", "company"),
        ("120 SAMPLE STREET", "company"),
        ("ROBERT SAMPLE", "person"),
        ("SAMPLE, PATRICIA", "person"),
        ("Robert & Patricia Sample", "person"),
        ("ZORVATH Q. SAMPLE", "person"),
        ("The Sample Family Irrevocable Trust", "person"),
        ("Robert Sample as Receiver", "person"),
        ("rentals@example.com", "none"),
        ("SAME AS ABOVE", "none"),
        ("N/A", "none"),
        ("555-0100", "none"),
        ("", "none"),
    ],
)
def test_kind_of_name(name: str, kind: str) -> None:
    assert _kind(name) == kind


def test_a_people_column_keeps_only_clear_companies() -> None:
    assert _kind("Zorvath Qellin", person_field=True) == "person"
    assert _kind("Robert Tower", person_field=True) == "person"
    assert _kind("Example Square", person_field=True) == "company"
    assert _kind("Example Property Management", person_field=True) == "company"


def test_spellings_of_one_company_share_a_key() -> None:
    names = ("A.B.C. Residential", "ABC RESIDENTIAL LLC", "AbcResidential", "The ABC Residential")
    assert len({_key(name) for name in names}) == 1
    assert _key("Acme Realty") != _key("Acme Management")


@pytest.mark.parametrize(
    "options",
    [
        {"registry": "boston"},
        {"registry": "seattle", "role": "owner"},
        {"registry": "seattle", "place": "Tacoma"},
        {"registry": "new-york-city", "place": "Yonkers"},
        {"registry": "oregon", "zip_code": "970"},
        {"registry": "oregon", "min_units": 20, "max_units": 10},
        {"registry": "oregon", "state": "OR"},
    ],
)
async def test_bad_options_are_refused(city: Publisher, options: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        await city.ask("managers.search", **options)


async def test_a_manager_needs_a_name(city: Publisher) -> None:
    with pytest.raises(ValidationError):
        await city.ask("managers.properties", registry="oregon", manager="...")


UNREADABLE = {
    "block page": httpx.Response(200, html="<html><body>You have been blocked</body></html>"),
    "json": httpx.Response(200, json={"status": "ok"}),
    "empty body": httpx.Response(200, text=""),
    "renamed column": httpx.Response(200, text='"name","n"\n"Acme","1"\n'),
    "server error": httpx.Response(503, text="busy"),
    "rejected": httpx.Response(400, json={"error": True, "message": "No such column"}),
}


@pytest.mark.parametrize("registry", ["oregon", "new-york-city", "seattle"])
@pytest.mark.parametrize("reply", UNREADABLE)
async def test_unreadable_answers_are_errors(settings: Settings, registry: str, reply: str) -> None:
    sent = UNREADABLE[reply]
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                sent.status_code, headers=sent.headers, content=sent.content
            )
        ),
        resolve_dns=False,
    )
    adapter = RentalManagersAdapter(http)
    for capability, more in (("managers.search", {}), ("managers.properties", {"manager": "Acme"})):
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, capability, {"registry": registry, **more})


@pytest.mark.parametrize("registry", ["oregon", "new-york-city", "seattle"])
async def test_an_empty_register_is_an_error(settings: Settings, registry: str) -> None:
    publisher = Publisher(settings, lambda table, query: [])
    with pytest.raises(UpstreamError, match="empty table"):
        await publisher.ask("managers.search", registry=registry)


async def test_a_count_that_is_not_a_number_is_an_error(settings: Settings) -> None:
    publisher = Publisher(settings, lambda table, query: [["Acme LLC , Acme LLC", 1, "many", 1]])
    with pytest.raises(UpstreamError, match="not a number"):
        await publisher.ask("managers.search", registry="seattle")


async def test_a_table_that_may_be_cut_is_an_error(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rental_managers, "_MOST_ROWS", 6)
    publisher = Publisher(settings, seattle)
    with pytest.raises(UpstreamError, match="larger"):
        await publisher.ask("managers.search", registry="seattle")


@pytest.mark.parametrize(
    "names",
    [
        ("Alder and Birch Management", "ALDER & BIRCH MGMT LLC"),
        ("Alder Prop. Serv.", "Alder Property Services"),
        ("Alder Housing of New York", "ALDER HOUSING OF NY"),
        ("Alder RE Group", "Alder Real Estate Group"),
    ],
)
def test_short_forms_share_a_key(names: tuple[str, str]) -> None:
    assert _key(names[0]) == _key(names[1])


async def test_a_building_in_care_of_a_manager_counts_for_the_manager(settings: Settings) -> None:
    names: Table = [
        ["Alder Homes C/O Fernhollow Management", 1, 40, 1],
        ["Fernhollow Management LLC", 2, 60, 2],
    ]
    harbor = Publisher(settings, lambda _table, _query: names)
    (row,) = (await harbor.ask("managers.search", registry="seattle")).data["managers"]
    assert (row["properties_in_register"], row["units_in_register"]) == (3, 100)


async def test_an_unclear_name_needs_a_clear_company_with_that_name(settings: Settings) -> None:
    names: Table = [
        ["Zorvath Qellin , Zorvath Qellin", 1, 10, 1],
        ["Zorvath Qellin LLC", 1, 20, 1],
        ["Ostrava Pellin , Ostrava Pellin", 1, 30, 1],
    ]
    harbor = Publisher(settings, lambda _table, _query: names)
    result = await harbor.ask("managers.search", registry="seattle")
    (row,) = result.data["managers"]
    assert row["units_in_register"] == 30
    assert "Ostrava" not in str(result.data)
    assert result.data["left_out"]["unclear_name"]["units_in_register"] == 30


async def test_philadelphia_minneapolis_dc_and_new_orleans_registers(settings: Settings) -> None:
    phl_csv = (
        "licensenum,legalname,business_name,opa_owner,address,zip,numberofunits,"
        "initialissuedate,expirationdate\n"
        "1001,ARDLEIGH GARDENS 2007 LLC,ARDLEIGH GARDENS 2007 LLC,ARDLEIGH HOLDINGS LP,"
        "615 E UPSAL ST,19119-3953,26.0,2020-01-02 00:00:00+00,2027-02-28 00:00:00+00\n"
        "1002,ARDLEIGH GARDENS 2007 LLC,,ARDLEIGH HOLDINGS LP,"
        "617 E UPSAL ST,19119-3953,14.0,2020-01-02 00:00:00+00,2027-02-28 00:00:00+00\n"
    )
    mpls_meta = {
        "editingInfo": {"dataLastEditDate": 1735689600000},
        "fields": [
            {"name": name}
            for name in (
                "OBJECTID licenseNumber address licensedUnits ownerName applicantName "
                "applicantPhone neighborhoodDesc communityDesc tier shortTermRental "
                "issueDate expirationDate"
            ).split()
        ],
    }
    mpls_rows = {
        "features": [
            {
                "attributes": {
                    "OBJECTID": 1,
                    "licenseNumber": "LIC422665",
                    "address": "811 4TH ST NE",
                    "licensedUnits": "12",
                    "ownerName": "NORTHLOOP PROPERTIES LLC",
                    "applicantName": "TWIN CITIES MANAGEMENT INC",
                    "applicantPhone": "612-555-0101",
                    "neighborhoodDesc": "St. Anthony West",
                    "communityDesc": "Northeast",
                    "tier": "Tier 1",
                    "shortTermRental": "No",
                    "issueDate": "2025-03-30 14:06:20",
                    "expirationDate": "2027-03-01 00:00:00",
                }
            }
        ]
    }
    dc_meta = {
        "fields": [
            {"name": name}
            for name in (
                "OBJECTID CUSTOMERNUMBER BUSINESSACTIVITY ENTITYNAME ENTITYTRADENAME "
                "AGENTENTITY PREMISEADDRESS WARD INITIALISSUEDATE LICENSEENDDATE"
            ).split()
        ],
    }
    dc_rows = {
        "features": [
            {
                "attributes": {
                    "OBJECTID": 1,
                    "CUSTOMERNUMBER": "500525003438",
                    "BUSINESSACTIVITY": "Apartment",
                    "ENTITYNAME": "DUPONT CIRCLE HOLDINGS LLC",
                    "ENTITYTRADENAME": "DUPONT APTS",
                    "AGENTENTITY": "MCENEARNEY PROPERTY MANAGEMENT LLC",
                    "PREMISEADDRESS": "522 21ST ST NW, Washington, DC, 20006, USA",
                    "WARD": "Ward 2",
                    "INITIALISSUEDATE": 1756872000000,
                    "LICENSEENDDATE": 1822276800000,
                }
            }
        ]
    }
    nola_csv = (
        "license_number,address,license_type,current_status,expired,expiration_date,issue_date,"
        "contact_name,contact_phone,license_holder_name,operator_permit_number,bedroom_limit,link\n"
        "23-CSTR-04858,705 Camp St Apt 203,Short Term Rental Commercial Owner,Issued,No,"
        "2027-08-25T23:59:00.000,2026-09-02T10:54:08.000,Jane Chaisson,504-875-9888,"
        "Fuselier Realty LLC,25-OSTR-25771,3,https://onestopapp.nola.gov/1\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "phl.carto.com" in url:
            return httpx.Response(200, text=phl_csv)
        if "Active_Rental_Licenses/FeatureServer/0/query" in url:
            return httpx.Response(200, json=mpls_rows)
        if "Active_Rental_Licenses/FeatureServer/0" in url:
            return httpx.Response(200, json=mpls_meta)
        if "FEEDS/DCRA/FeatureServer/0/query" in url:
            return httpx.Response(200, json=dc_rows)
        if "FEEDS/DCRA/FeatureServer/0" in url:
            return httpx.Response(200, json=dc_meta)
        if "data.nola.gov" in url:
            return httpx.Response(200, text=nola_csv)
        return httpx.Response(404)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = RentalManagersAdapter(http)
    try:
        phl = await call_adapter(adapter, "managers.search", {"registry": "philadelphia"})
        assert phl.data["managers"][0]["manager"] == "ARDLEIGH GARDENS 2007 LLC"
        assert phl.data["managers"][0]["units_in_register"] == 40
        assert phl.data["managers"][0]["properties_in_register"] == 2

        mpls = await call_adapter(
            adapter, "managers.search", {"registry": "minneapolis", "place": "Northeast"}
        )
        assert mpls.data["managers"][0]["manager"] == "TWIN CITIES MANAGEMENT INC"
        assert mpls.data["managers"][0]["units_in_register"] == 12
        assert "@" not in str(mpls.data)

        dc = await call_adapter(
            adapter, "managers.search", {"registry": "washington-dc", "place": "Ward 2"}
        )
        assert dc.data["managers"][0]["manager"] == "DUPONT APTS"

        nola = await call_adapter(
            adapter,
            "managers.search",
            {"registry": "new-orleans-short-term-rentals", "role": "owner"},
        )
        assert nola.data["managers"][0]["manager"] == "Fuselier Realty LLC"
        assert "@" not in str(nola.data)
    finally:
        await http.close()

