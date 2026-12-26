from __future__ import annotations

import csv
import io
from typing import Any

import httpx
import pytest

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.florida_lodging import _COLUMNS, HOST, URLS, read_florida_lodging

STAMP = "Mon, 21 Dec 2026 11:00:00 GMT"


def licence(number: str, rank: str, holder: str, units: object, **more: Any) -> dict[str, str]:
    """One row of the state's file. Short names stand for its long column names."""
    names = {
        "kind": "Modifier Code",
        "trading": "Business Name",
        "mail": "Mailing Name",
        "mail_city": "Mailing City",
        "mail_state": "Mailing State Code",
        "phone": "Primary Phone Number",
        "site_phone": "Secondary Phone Number",
        "street": "Location Street Address",
        "unit": "Location Address Line 2",
        "city": "Location City",
        "zip": "Location Zip Code",
        "county": "Location County",
        "status": "Primary Status Code",
        "expires": "License Expiry Date",
    }
    row = dict.fromkeys(_COLUMNS, "") | {
        "Board Code": "200",
        "License Type Code": "2001",
        "Licensee Name": holder,
        "Rank Code": rank,
        "Location Street Address": f"{number[-2:]} SAMPLE ST",
        "Location City": "EXAMPLE BEACH",
        "Location State Code": "FL",
        "Location Zip Code": "32541",
        "Location County": "Okaloosa",
        "License Number": number,
        "Primary Status Code": "20",
        "Secondary Status Code": "10",
        "License Expiry Date": "06/01/2099",
        "Number of Seats or Rental Units": str(units),
    }
    return row | {names[key]: value for key, value in more.items()}


def lodging_file(rows: list[dict[str, str]], columns: tuple[str, ...] = _COLUMNS) -> bytes:
    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(columns)
    writer.writerows([row.get(name, "") for name in columns] for row in rows)
    return text.getvalue().encode()


FILLER = [licence("NAP9900000", "NAPT", "FILLER HOMES LLC", 2, city="FAR TOWN", county="Leon")]


def lodging_answer(request: httpx.Request, rows: list[dict[str, str]]) -> httpx.Response:
    """The first region holds the rows and the six others one apartment house each."""
    assert request.url.host == HOST
    region = URLS.index(str(request.url))
    held = rows if region == 0 else [FILLER[0] | {"License Number": f"NAP990000{region}"}]
    return httpx.Response(200, content=lodging_file(held), headers={"last-modified": STAMP})


async def read(settings: Settings, answer: Any) -> Any:
    http = HttpGateway(settings, transport=httpx.MockTransport(answer), resolve_dns=False)
    try:
        return await read_florida_lodging(http)
    finally:
        await http.close()


async def test_a_licence_for_many_homes_is_read_once_with_all_its_homes(settings: Settings) -> None:
    rows = [
        licence("CND1", "CNDO", "ACME STAYS LLC", 2, kind="CLCT", unit="UNIT 1"),
        licence("CND1", "CNDO", "ACME STAYS LLC", 2, kind="CLCT", unit="UNIT 2"),
        licence("HOT1", "HOTL", "EXAMPLE HOTEL LLC", 120, status="46", expires="bad"),
        licence("MOT1", "MOTL", "OLD ROAD INC", 0),
    ]
    register = await read(settings, lambda request: lodging_answer(request, rows))
    held = {row.number: row for row in register.licenses}
    assert (held["CND1"].units, held["CND1"].kind) == (2, "collective")
    assert [home.unit for home in held["CND1"].homes] == ["UNIT 1", "UNIT 2"]
    assert held["CND1"].current and held["CND1"].expires == "2099-06-01"
    assert not held["HOT1"].current and held["HOT1"].expires is None
    # No rooms given is not a hotel with zero rooms.
    assert held["MOT1"].units is None
    assert register.updated == "2026-12-21" and register.unreadable_rows == 0


@pytest.mark.parametrize(
    "content",
    [
        b"<html>Sign in</html>",
        b"",
        lodging_file([], _COLUMNS),
        lodging_file(FILLER, ("Changed", *_COLUMNS[1:])),
        lodging_file([FILLER[0] | {"Rank Code": "XXXX"}] * 9),
    ],
)
async def test_another_file_is_an_error_and_not_an_empty_register(
    settings: Settings, content: bytes
) -> None:
    with pytest.raises(UpstreamError):
        await read(settings, lambda request: httpx.Response(200, content=content))


async def test_a_refusal_is_an_error(settings: Settings) -> None:
    with pytest.raises(UpstreamError):
        await read(settings, lambda request: httpx.Response(403))


async def test_a_few_broken_rows_are_counted(settings: Settings) -> None:
    broken = [FILLER[0] | {"Board Code": "ST"}]
    register = await read(settings, lambda request: lodging_answer(request, [*FILLER, *broken]))
    assert register.unreadable_rows == 1
