from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError
from test_florida_lodging import licence, lodging_answer
from test_hotel_operators import RUNS, Publisher, file, hotel

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.florida_lodging import HOST
from pergamon.providers.hotel_operators import _SILENT, HotelOperatorsAdapter
from pergamon.providers.hotel_search import _start
from pergamon.providers.texas_hotels import HOST as TEXAS_HOST

BEACH = {
    "state": "FL",
    "addr:city": "Example Beach",
    "addr:postcode": "32541",
    "phone": "+1 850-555-0101",
}


@pytest.fixture
def publisher() -> Publisher:
    publisher = Publisher()
    marriott = [
        hotel(1, "gm@maplehotels.com", rooms=137, name="Courtyard Example Beach", **BEACH),
        hotel(2, name="Courtyard Springfield Airport", rooms=90),
        hotel(3, "a@oakmgmt.com", name="Moxy Springfield", brand="Moxy", rooms=0),
    ]
    quiet = [
        hotel(41, name="Globex Inn Springfield", brand="Globex Inn"),
        hotel(42, name="Harbor Suites", brand="Harbor Suites", state="FL"),
    ]
    for run in RUNS:
        publisher.files[run, "marriott_hotels"] = file(marriott)
        publisher.files[run, "hilton"] = file(quiet)
    return publisher


LICENCES = [
    # The same hotel as the chain's first row, with another count of rooms.
    licence("HOT1", "HOTL", "BEACH OWNER LLC", 140, trading="COURTYARD", street="1 MAIN ST"),
    licence("HOT2", "HOTL", "THE DUNES INC", 540, trading="DUNES HOTEL", site_phone="8505550199"),
    licence("MOT3", "MOTL", "SMITH, JOHN R", 12, trading="GLOBEX INN DESTIN"),
    licence("CND4", "CNDO", "ACME STAYS LLC", 30, trading="DUNES CONDOS"),
]


@pytest.fixture
async def adapter(settings: Settings, publisher: Publisher):
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == HOST:
            return lodging_answer(request, LICENCES)
        if request.url.host == TEXAS_HOST:
            return httpx.Response(404)
        return publisher(request)

    http = HttpGateway(settings, transport=httpx.MockTransport(answer), resolve_dns=False)
    yield HotelOperatorsAdapter(http)
    await http.close()


async def find(adapter: HotelOperatorsAdapter, **options: Any) -> dict[str, Any]:
    result = await call_adapter(adapter, "hotels.search", options)
    assert result.source_urls
    data: dict[str, Any] = result.data
    return data


async def test_the_chain_and_the_licence_of_one_hotel_are_joined(adapter) -> None:
    data = await find(adapter, name="Courtyard by Marriott Example Beach")
    (row,) = data["hotels"]
    assert (row["rooms"], row["rooms_from"][:8], row["rooms_as_of"]) == (
        137,
        "Marriott",
        "2026-12-12",
    )
    assert row["rooms_on_licence"] == 140
    assert row["licence_holder"] == "BEACH OWNER LLC"
    assert (row["brand"], row["operator_domain"]) == ("Courtyard", "maplehotels.com")
    assert [source["as_of"] for source in row["sources"]] == ["2026-12-12", "2026-12-21"]


async def test_an_independent_hotel_has_rooms_and_owner_from_its_licence(adapter) -> None:
    data = await find(adapter, name="The Dunes", city="Example Beach")
    (row,) = data["hotels"]
    assert (row["rooms"], row["licence_holder"], row["brand"]) == (540, "THE DUNES INC", None)
    assert row["rooms_from"] == "Florida lodging licence"
    assert (await find(adapter, phone="(850) 555-0199"))["hotels"][0]["name"] == "DUNES HOTEL"
    assert (await find(adapter, owner="Dunes Inc."))["hotels_found"] == 1


async def test_a_licensed_hotel_takes_the_brand_its_name_starts_with(adapter) -> None:
    data = await find(adapter, name="Globex Inn", state="FL")
    (row,) = data["hotels"]
    assert (row["brand"], row["chain"]) == ("Globex Inn", "Hilton")
    assert row["brand_from"] == "the hotel's name on its licence"
    # The licence is held by a private person.
    assert "SMITH" not in str(data) and "private person" in row["licence_holder"]


async def test_a_hotel_of_a_chain_without_emails_has_a_brand_and_no_rooms(adapter) -> None:
    data = await find(adapter, name="Globex Inn Springfield")
    (row,) = data["hotels"]
    assert row["brand"] == "Globex Inn" and row["rooms"] is None and row["rooms_reason"]
    # A search in every state still answers when one register is away.
    assert "The hotel tax permits of Texas could not be read now." in data["notes"]
    with pytest.raises(UpstreamError):
        await find(adapter, name="Globex Inn", state="TX")


async def test_hotels_without_a_room_count_are_counted_and_not_returned(adapter) -> None:
    data = await find(adapter, state="FL", min_rooms=100, max_rooms=600)
    assert [(row["rooms"], row["state"]) for row in data["hotels"]] == [(540, "FL"), (137, "FL")]
    assert data["hotels_without_rooms_left_out"] == 1


async def test_a_state_without_a_register_is_named(adapter, publisher) -> None:
    data = await find(adapter, state="Ohio", min_rooms=80)
    assert [row["name"] for row in data["hotels"]] == ["Courtyard Springfield Airport"]
    assert any("No public register read here" in note and "OH" in note for note in data["notes"])
    # The quiet chains and Florida have nothing to add here.
    assert not any("hilton" in read for read in publisher.whole_reads)
    data = await find(adapter, name="Grand Example", state="TN")
    assert data["hotels"] == [] and "does not show" in data["notes"][0]


async def test_an_address_and_a_brand_narrow_the_search(adapter) -> None:
    data = await find(adapter, address="2 Main Street", city="Springfield")
    assert [row["name"] for row in data["hotels"]] == ["Courtyard Springfield Airport"]
    data = await find(adapter, brand="Moxy")
    assert [row["name"] for row in data["hotels"]] == ["Moxy Springfield"]
    with pytest.raises(InvalidOptions, match="Brands:"):
        await find(adapter, brand="Initech Suites")


async def test_a_page_of_hotels_can_be_followed(adapter) -> None:
    result = await call_adapter(adapter, "hotels.search", {"state": "OH", "limit": 1})
    assert result.page.next_cursor == "1"
    assert len((await find(adapter, state="OH", limit=1, offset=1))["hotels"]) == 1


async def test_a_foreign_licence_file_is_an_error(settings: Settings, publisher) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == HOST:
            return httpx.Response(200, text="<html>Sign in</html>")
        return publisher(request)

    http = HttpGateway(settings, transport=httpx.MockTransport(answer), resolve_dns=False)
    with pytest.raises(UpstreamError):
        await find(HotelOperatorsAdapter(http), state="FL")
    await http.close()


async def test_missing_chains_are_named(adapter) -> None:
    note = next(n for n in (await find(adapter, state="OH"))["notes"] if "No recent list" in n)
    assert all(chain in note for chain in _SILENT if chain != "Hilton")


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"min_rooms": 100},
        {"state": "Ontario"},
        {"phone": "555 0100 99"},
        {"address": "Main Street", "city": "Springfield"},
        {"address": "2 Main Street", "name": "Courtyard"},
        {"state": "FL", "min_rooms": 9, "max_rooms": 2},
    ],
)
async def test_searches_without_a_place_or_name_are_refused(adapter, options) -> None:
    with pytest.raises(ValidationError):
        await find(adapter, **options)


def test_a_brand_is_compared_by_its_telling_words() -> None:
    assert _start("The Ritz-Carlton Hotel") == ("ritz", "carlton")
