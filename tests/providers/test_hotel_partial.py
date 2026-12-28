"""X5: a part of a hotel answer that could not be read is named, never kept and read again."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from test_florida_lodging import licence, lodging_answer
from test_hotel_operators import IHG, MARRIOTT, RUNS, SONESTA, Publisher, file, hotel
from test_texas_hotels import Texas

from pergamon.cache import MemoryCache
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest, ExecuteResponse
from pergamon.errors import UpstreamError
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.providers import bulk_files, hotel_permits, texas_hotels
from pergamon.providers.florida_lodging import HOST as FLORIDA_HOST
from pergamon.providers.hotel_gaps import MAP_HOST
from pergamon.providers.hotel_operators import HotelOperatorsAdapter
from pergamon.registry import ProviderRegistry

LISTS = "alltheplaces-data"


class Hotels:
    """All publishers of the hotel source. ``refused`` is a part of the addresses that refuse."""

    def __init__(self, settings: Settings) -> None:
        self.refused: str | None = None
        self.asked: list[str] = []
        self.texas = Texas()
        self.chains: Publisher = self.texas.chains
        courtyard = hotel(11, name="Courtyard Example City", rooms=120, state="TX")
        courtyard["properties"] |= {
            "addr:street_address": "10 North Elm Street",
            "addr:city": "Example City",
            "addr:postcode": "75001",
        }
        quiet = [hotel(n, name=f"Globex Inn {n}", brand="Globex Inn") for n in range(41, 63)]
        for run in RUNS:
            self.chains.files[run, "marriott_hotels"] = file([*MARRIOTT, courtyard])
            self.chains.files[run, "hilton"] = file(quiet)
        self.http = HttpGateway(settings, transport=httpx.MockTransport(self), resolve_dns=False)
        registry = ProviderRegistry([HotelOperatorsAdapter(self.http)])
        self.gateway = Gateway(
            settings=settings, registry=registry, http=self.http, cache=MemoryCache()
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.asked.append(url)
        if self.refused and self.refused in url:
            return httpx.Response(403, text="Blocked")
        if request.url.host == FLORIDA_HOST:
            rows = [licence("HOT1", "HOTL", "DUNES OWNER LLC", 540, trading="GRAND DUNES HOTEL")]
            return lodging_answer(request, rows)
        if request.url.host == MAP_HOST:
            return httpx.Response(200, json=[])
        return self.texas(request)

    async def ask(self, capability: str, **options: Any) -> ExecuteResponse:
        request = ExecuteRequest(provider="hotel-operators", capability=capability, options=options)
        return await self.gateway.execute(request, request_id="t")


@pytest.fixture
async def hotels(settings: Settings):
    found = Hotels(settings)
    yield found
    await found.http.close()


COURTYARD = {"name": "Courtyard Example City"}


@pytest.mark.parametrize(
    ("capability", "options", "refused", "said", "kept"),
    [
        ("operators.search", {}, "sonesta", "Sonesta list could not be read now", "maplehotels"),
        ("operators.hotels", {"operator": "maplehotels.com"}, "marriott", "Marriott", "maple"),
        ("chains.coverage", {}, "output/hilton", "could not be checked now: Hilton", "Marriott"),
        ("hotels.search", COURTYARD, "output/hilton", "Hilton", "COURTYARD"),
        ("hotels.search", COURTYARD, "output/sonesta", "Sonesta", "COURTYARD"),
        ("hotels.search", COURTYARD, FLORIDA_HOST, "lodging licences of Florida", "COURTYARD"),
        ("hotels.search", COURTYARD, "hdzd-884n", "hotel tax permits of Texas", "Courtyard"),
        ("hotels.search", COURTYARD, texas_hotels._TAXPAYERS, "Texas did not", "Courtyard"),
        ("hotels.search", {"owner": "Dunes Owner"}, texas_hotels._TAXPAYERS, "Texas", "GRAND"),
        ("hotels.search", COURTYARD, LISTS, "hotel lists of Marriott", "COURTYARD"),
        (
            "hotels.search",
            {"name": "Elsewhere Lodge", "city": "Springfield"},
            MAP_HOST,
            "OpenStreetMap",
            "",
        ),
        ("hotels.planned", {}, "data.seattle.gov", "Seattle", "9 EXAMPLE RD"),
    ],
)
async def test_x5_a_refused_part_is_named_and_read_again(
    hotels: Hotels, capability: str, options: Any, refused: str, said: str, kept: str
) -> None:
    hotels.texas.cities["data.austintexas.gov"] = [
        {
            "original_address1": "9 EXAMPLE RD",
            "issue_date": "2026-12-01T00:00:00.000",
            "description": "Construct a new 5 story hotel",
        }
    ]
    hotels.refused = refused
    short = await hotels.ask(capability, **options)
    assert short.partial
    assert isinstance(short.data, dict)
    assert said in str(short.data["notes"])
    assert kept.casefold() in str({**short.data, "notes": ""}).casefold()

    hotels.refused = None
    whole = await hotels.ask(capability, **options)
    assert not whole.partial and not whole.provenance.cache_hit
    assert "could not be" not in str(whole.data) and "did not answer" not in str(whole.data)
    assert (await hotels.ask(capability, **options)).provenance.cache_hit


async def test_x5_the_lists_that_were_read_are_not_read_again(hotels: Hotels) -> None:
    hotels.refused = "sonesta"
    await hotels.ask("operators.search")
    hotels.asked.clear()
    await hotels.ask("operators.search")
    assert hotels.asked and all("sonesta" in url for url in hotels.asked)


@pytest.mark.parametrize(
    ("refused", "capability", "options"),
    [
        ("sonesta", "operators.search", {"chain": "Sonesta"}),
        ("sonesta", "operators.hotels", {"operator": "birchlodging.com", "chain": "Sonesta"}),
        # Holiday Inn is a brand of the list that was refused, so it is not an unknown brand.
        ("ihg_hotels", "operators.search", {"brand": "Holiday Inn"}),
        ("ihg_hotels", "hotels.search", {"brand": "Holiday Inn"}),
        (LISTS, "operators.search", {}),
        (LISTS, "hotels.search", {"state": "OH"}),
        (FLORIDA_HOST, "hotels.search", {"state": "FL", "name": "Dunes"}),
        ("hdzd-884n", "hotels.search", {"state": "TX", "name": "Oak Motel"}),
        (hotel_permits.HOSTS[0], "hotels.planned", {"city": "austin"}),
    ],
)
async def test_x5_a_question_that_needs_the_refused_part_fails(
    hotels: Hotels, refused: str, capability: str, options: Any
) -> None:
    hotels.refused = refused
    with pytest.raises(UpstreamError):
        await hotels.ask(capability, **options)


async def test_x5_an_unread_older_list_does_not_erase_the_new_one(
    hotels: Hotels, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A list with a hole is read again after some minutes. Here they are over at once.
    monkeypatch.setattr(bulk_files, "_HOLE_SECONDS", 0.0, raising=False)
    old = "2026-08-01-13-00-00"
    weeks = [f"2026-{month}-13-00-00" for month in ("11-14", "11-07", "10-31", "10-24", "10-17")]
    hotels.chains.history += [{"run_id": run} for run in (*weeks, old)]
    for run in (*RUNS, *weeks):
        hotels.chains.files[run, "ihg_hotels"] = file(IHG)
        hotels.chains.files[run, "sonesta"] = file(SONESTA)
    texas = [hotel(100 + n, "a@oakmgmt.com", state="TX") for n in range(30)]
    hotels.chains.files[old, "sonesta"] = file([*SONESTA, *texas])
    hotels.refused = f"{old}/output"
    short = await hotels.ask("operators.hotels", operator="birchlodging.com")
    assert short.partial and isinstance(short.data, dict)
    assert short.data["hotels_found"] == 2
    assert "An older Sonesta list" in str(short.data["notes"])
    hotels.refused = None
    whole = await hotels.ask("operators.hotels", operator="oakmgmt.com")
    assert not whole.partial and isinstance(whole.data, dict)
    assert whole.data["hotels_found"] == 2 + 30


async def test_x7_a_held_hotel_list_keeps_the_time_it_was_read(hotels: Hotels) -> None:
    first = await hotels.ask("operators.search")
    hotels.refused = "https://"
    second = await hotels.ask("operators.hotels", operator="birchlodging.com")
    held = second.provenance.oldest_read_at
    assert held is not None and held <= first.provenance.fetched_at
    assert not second.partial
