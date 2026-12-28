from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError
from test_hotel_operators import RUNS, Publisher, file, hotel

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import hotel_operators, hotel_permits, hotel_search, texas_hotels
from pergamon.providers.bulk_files import DiskCache
from pergamon.providers.hotel_operators import HotelOperatorsAdapter


def permit(number: str, name: str, door: str, street: str, starts: str, **more: Any) -> Any:
    return {
        "tp_number": number,
        "loc_number": "1",
        "loc_name": name,
        "address_number": door,
        "address_text": street,
        "loc_city": "EXAMPLE CITY",
        "loc_zip": "75001",
        "loc_state": "TX",
        "naics": "721110",
        "resp_begin_date": f"{starts}T00:00:00.000",
        **more,
    }


PERMITS = [
    permit("32000000001", "COURTYARD EXAMPLE CITY", "10", "N ELM ST", "2015-01-01"),
    permit("32000000002", "OAK MOTEL", "20", "OAK AVE", "2026-05-01"),
    permit("32000000009", "OLD OAK MOTEL", "20", "OAK AVE STE 1", "2010-01-01")
    | {"out_of_business_date": "2026-04-30T00:00:00.000"},
    permit("32000000003", "THE GRAND EXAMPLE HOTEL", "1009", "1009 TX 21", "2027-02-01"),
    permit("32000000004", "JOHN SMITH", "40", "PINE ST", "2026-06-01"),
    permit("21234567890", "PRIVATE INN", "50", "PINE ST", "2026-06-01"),
    # No list of given names holds this one.
    permit("32000000005", "QUILLETHA VORRINGTON", "60", "PINE ST", "2026-06-01"),
    permit("32000000006", "THE VORRINGTON", "70", "PINE ST", "2026-03-01"),
]
COMPANIES = [
    {"taxpayer_number": "32000000001", "taxpayer_name": "ELM LODGING LLC"},
    {"taxpayer_number": "32000000006", "taxpayer_name": "VORRINGTON HOTEL LLC"},
    {
        "taxpayer_number": "32000000003",
        "taxpayer_name": "GRAND EXAMPLE OWNER LP",
        "taxpayer_city": "OTHER CITY",
        "taxpayer_state": "OK",
    },
]


class Texas:
    def __init__(self) -> None:
        self.chains = Publisher()
        self.permits: Any = PERMITS
        self.cities: dict[str, Any] = {}
        self.asked: list[httpx.URL] = []
        rows = [
            hotel(1, name="Courtyard Example City", rooms=120, state="TX") | {},
        ]
        rows[0]["properties"] |= {
            "addr:street_address": "10 North Elm Street",
            "addr:city": "Example City",
            "addr:postcode": "75001",
        }
        for run in RUNS:
            self.chains.files[run, "marriott_hotels"] = file(rows)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request.url)
        host, path = request.url.host, request.url.path
        if host in hotel_permits.HOSTS:
            found = self.cities.get(host, [])
            return found if isinstance(found, httpx.Response) else httpx.Response(200, json=found)
        if host != texas_hotels.HOST:
            return self.chains(request)
        if path.startswith("/api/views/"):
            return httpx.Response(200, json={"rowsUpdatedAt": 1_798_200_000})
        if "hdzd-884n" in path:
            return httpx.Response(200, json=self.permits)
        where = request.url.params["$where"]
        rows = [
            row
            for row in COMPANIES
            if row["taxpayer_number"] in where
            or (
                "upper(" in where
                and all(w in where for w in ("GRAND", "OWNER"))
                and "OK" in str(row)
            )
        ]
        return httpx.Response(200, json=rows)


@pytest.fixture
def texas() -> Texas:
    return Texas()


@pytest.fixture
async def adapter(settings: Settings, texas: Texas):
    http = HttpGateway(settings, transport=httpx.MockTransport(texas), resolve_dns=False)
    yield HotelOperatorsAdapter(http)
    await http.close()


async def find(adapter: HotelOperatorsAdapter, **options: Any) -> dict[str, Any]:
    result = await call_adapter(adapter, "hotels.search", {"state": "TX", **options})
    data: dict[str, Any] = result.data
    return data


async def test_the_owner_of_a_texas_hotel_comes_from_its_tax_permit(adapter) -> None:
    (row,) = (await find(adapter, name="Courtyard Example City"))["hotels"]
    assert (row["rooms"], row["brand"]) == (120, "Courtyard")
    assert (row["licence_holder"], row["permit_starts"]) == ("ELM LODGING LLC", "2015-01-01")
    assert row["earlier_permit_at_address"] is False
    assert [one["source"] for one in row["sources"]][1] == "Texas hotel tax permit"
    # An independent hotel is found too, and its owner's office can be elsewhere.
    data = await find(adapter, owner="Grand Example Owner")
    (row,) = data["hotels"]
    assert row["name"] == "THE GRAND EXAMPLE HOTEL"
    assert row["licence_holder_office"] == "Other City, OK"
    assert row["street"] == "1009 TX 21"
    assert "no revenue" in str(data["notes"])


async def test_the_name_of_a_taxpayer_is_read_again_after_two_days(
    adapter: HotelOperatorsAdapter, texas: Texas, monkeypatch: pytest.MonkeyPatch
) -> None:
    def named() -> int:
        return sum(texas_hotels._TAXPAYERS in url.path for url in texas.asked)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime.now(tz) - timedelta(days=2)

    with monkeypatch.context() as patch:
        patch.setattr(texas_hotels, "datetime", Clock)
        await find(adapter, name="Courtyard Example City")
        once = named()
        await find(adapter, name="Courtyard Example City")
        assert named() == once > 0
    await find(adapter, name="Courtyard Example City")
    assert named() > once


async def test_new_hotels_and_hotels_with_a_new_owner(adapter) -> None:
    data = await find(adapter, permit_from="2026-01-01")
    assert [(one["name"], one["earlier_permit_at_address"]) for one in data["hotels"]] == [
        ("THE GRAND EXAMPLE HOTEL", False),
        ("OAK MOTEL", True),
        ("THE VORRINGTON", False),
    ]
    # The taxpayer is not in the list of companies.
    assert data["hotels"][1]["licence_holder"] is None
    data = await find(adapter, permit_from="2026-01-01", new_hotels_only=True)
    assert [one["permit_starts"] for one in data["hotels"]] == ["2027-02-01", "2026-03-01"]
    data = await find(adapter, permit_from="2026-01-01", permit_to="2026-12-31")
    assert [one["name"] for one in data["hotels"]] == ["OAK MOTEL", "THE VORRINGTON"]


async def test_private_people_are_not_named(adapter) -> None:
    data = await find(adapter, city="Example City")
    assert "JOHN SMITH" not in str(data["hotels"]) and "PRIVATE INN" not in str(data["hotels"])
    assert "21234567890" not in str(data)
    assert "QUILLETHA" not in str(data) and "THE VORRINGTON" in str(data["hotels"])
    assert "2 places that carry or may carry the name of a private person" in str(data["notes"])


@pytest.mark.parametrize("rows", [[], [{"name": "x"}], {"error": True}, ["x"]])
async def test_changed_permits_raise(adapter, texas, rows) -> None:
    texas.permits = rows
    with pytest.raises(UpstreamError):
        await find(adapter, city="Example City")


@pytest.mark.parametrize(
    "options",
    [
        {"state": "FL", "permit_from": "2026-01-01"},
        {"state": None, "new_hotels_only": True},
        {"permit_from": "2026-02-01", "permit_to": "2026-01-01"},
    ],
)
async def test_permit_dates_need_texas(adapter, options) -> None:
    with pytest.raises(ValidationError):
        await find(adapter, **options)


def chicago(number: int, text: str, day: str, **more: Any) -> dict[str, Any]:
    return {
        "street_number": str(number),
        "street_direction": "W",
        "street_name": "EXAMPLE AVE",
        "work_description": text,
        "issue_date": f"{day}T00:00:00.000",
        "permit_status": "ACTIVE",
        **more,
    }


async def test_one_new_hotel_out_of_many_permits(adapter, texas) -> None:
    texas.cities["data.cityofchicago.org"] = [
        chicago(
            1,
            "PILES ONLY FOR A PROPOSED 23 STORY, 340 ROOM HOTEL",
            "2026-01-05",
            contact_1_type="OWNER",
            contact_1_name="EXAMPLE HOTEL OWNER LLC",
            contact_2_type="CONTRACTOR-GENERAL CONTRACTOR",
            contact_2_name="SMITH, JOHN",
            reported_cost="1000",
        ),
        chicago(1, "ERECTION STARTS: 1/2/2026 TOWER CRANE FOR HOTEL", "2026-03-05"),
        chicago(2, "NEW POOL AT EXISTING HOTEL", "2026-03-05"),
        chicago(3, "NEW 3 STORY SHELTER, FORMER HOTEL", "2026-03-05"),
    ]
    texas.cities["data.austintexas.gov"] = [
        {
            "original_address1": "9 EXAMPLE RD BLDG 2",
            "description": "NEW 5 STORY HOTEL",
            "issue_date": "2026-04-01T00:00:00.000",
            "housing_units": "1",
            "number_of_floors": "5",
            "total_job_valuation": "4000000",
            "contractor_company_name": "Example Builders Inc",
        }
    ]
    texas.cities["data.seattle.gov"] = httpx.Response(500)
    result = await call_adapter(adapter, "hotels.planned", {"since": "2025-01-01"})
    austin, first = result.data["hotels"]
    assert (austin["stories"], austin["rooms_or_units"]) == (5, None)
    assert (austin["builder"], austin["largest_cost_usd"]) == ("Example Builders Inc", 4_000_000)
    assert (first["stories"], first["rooms_or_units"], first["permits"]) == (23, 340, 2)
    assert (first["owner"], first["builder"]) == ("EXAMPLE HOTEL OWNER LLC", None)
    assert (first["first_issued"], first["last_issued"]) == ("2026-01-05", "2026-03-05")
    assert first["largest_cost_usd"] is None
    assert result.data["has_warnings"] is True
    assert result.primitives[0].address == "9 EXAMPLE RD BLDG 2, Austin, TX"
    assert "Seattle" in result.data["notes"][0]
    assert all("2025-01-01" in str(url) for url in texas.asked)


async def test_a_city_that_changed_its_permits_raises(adapter, texas) -> None:
    texas.cities["data.lacity.org"] = [{"note": "moved"}]
    with pytest.raises(UpstreamError, match="Los Angeles have changed"):
        await call_adapter(adapter, "hotels.planned", {"city": "los_angeles"})


def test_dates_of_a_permit() -> None:
    one = texas_hotels.parse([PERMITS[1]], "2026-12-24").permits[0]
    assert texas_hotels.is_new(one, date(2026, 5, 1), date(2026, 5, 1))
    assert not texas_hotels.is_new(one, date(2026, 5, 2), None)


async def test_an_owner_search_without_a_state_survives_texas(adapter, texas, monkeypatch) -> None:
    async def florida(http: Any) -> Any:
        return SimpleNamespace(licenses=(), updated="2026-12-01")

    monkeypatch.setattr(hotel_operators, "read_florida_lodging", florida)
    monkeypatch.setattr(texas_hotels, "_MOST_OWNED", 1)
    with pytest.raises(InvalidOptions, match="Add a word to owner"):
        await find(adapter, owner="Grand Owner")
    data = await find(adapter, state=None, owner="Grand Owner")
    assert data["hotels"] == [] and "Hotels in Texas are not in this answer" in str(data["notes"])


async def test_hotels_are_shown_when_their_taxpayers_cannot_be_named(adapter, monkeypatch) -> None:
    async def names(*_: Any) -> Any:
        raise UpstreamError("down")

    monkeypatch.setattr(texas_hotels.TexasHotels, "names", names)
    data = await find(adapter, name="Courtyard Example City")
    assert data["hotels"][0]["licence_holder"] is None
    assert "Texas did not give the names" in str(data["notes"])


async def test_slow_names_do_not_hold_up_the_hotels(adapter, monkeypatch) -> None:
    async def slow(*_: Any) -> Any:
        await asyncio.sleep(5)

    with monkeypatch.context() as patch:
        patch.setattr(texas_hotels, "_NAMES_SECONDS", 0.01)
        patch.setattr(texas_hotels.TexasHotels, "_companies", staticmethod(slow))
        data = await find(adapter, name="Courtyard Example City")
    assert data["hotels"][0]["licence_holder"] is None
    assert "a minute later" in str(data["notes"])
    data = await find(adapter, name="Courtyard Example City")
    assert data["hotels"][0]["licence_holder"] == "ELM LODGING LLC"


async def test_permits_are_read_once_a_day_with_a_folder(
    settings: Settings, texas: Texas, tmp_path: Path
) -> None:
    http = HttpGateway(settings, transport=httpx.MockTransport(texas), resolve_dns=False)
    disk = DiskCache(tmp_path, "example", 30)
    first = await texas_hotels.TexasHotels().permits(http, None, disk)
    asked = len(texas.asked)
    assert await texas_hotels.TexasHotels().permits(http, None, disk) == first
    assert first.permits and len(texas.asked) == asked
    await http.close()


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("3533 FM 1092 RD", "3533 FM 1092 Road", True),
        ("4257 I-35N", "4257 North IH-35", True),
        ("5701 LEGENDLAKE PKWY", "5701 Legend Lake Parkway", True),
        ("10 N ELM ST", "10 Oak Lane", False),
    ],
)
def test_one_street_is_written_in_several_ways(one: str, other: str, same: bool) -> None:
    assert hotel_search._same_street(one, other) is same
