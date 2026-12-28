from __future__ import annotations

import csv
import io
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import rental_licences
from pergamon.providers.rental_licences import _VIRGINIA_COLUMNS
from pergamon.providers.rental_managers import RentalManagersAdapter

STAMP = {"last-modified": "Tue, 22 Dec 2026 10:00:00 GMT"}


def virginia_file(rows: list[dict[str, str]]) -> str:
    lines = ["\t".join(_VIRGINIA_COLUMNS)]
    lines += ["\t".join(row.get(name, "") for name in _VIRGINIA_COLUMNS) for row in rows]
    return "\r\n".join(lines) + "\r\n"


def firm(number: str, name: str, city: str = "RICHMOND", until: str = "03/31/2099") -> Any:
    return {
        "BOARD": "02",
        "OCCUPATION": "26",
        "CERTIFICATE #": number,
        "BUSINESS NAME": name,
        "CITY": city,
        "STATE": "VA",
        "FIVE DIGIT ZIP CODE": "23219",
        "EXPIRATION DATE": until,
        "CERTIFICATION DATE": "03/08/1990",
        "LICENSE RANK": "FIRM",
    }


def virginia(request: httpx.Request) -> httpx.Response:
    if "0226f" in request.url.path:
        rows = [
            firm("0001", 'THE "ACME" RENTAL HOMES LLC'),
            firm("0002", "ACME RENTAL HOMES OF TIDEWATER INC", "NORFOLK"),
            firm("0003", "TRENTACME LLC"),
        ]
    else:
        rows = [
            firm("0104", "ACME RENTAL HOMES INC", until="01/31/2020"),
            firm("0105", "JOHN SMITH"),
        ]
    return httpx.Response(200, text=virginia_file(rows), headers=STAMP)


def florida(request: httpx.Request) -> httpx.Response:
    row = [""] * 21
    row[0], row[1], row[2] = "2502 Real Estate Corporation", "ACME REALTY LLC", "ACME STAYS"
    row[7], row[8], row[9], row[10] = "DESTIN", "FL", "32541", "Okaloosa"
    row[11:14], row[16], row[17] = ["12", "Current", "Active"], "31-MAR-28", "CQ12"
    text = io.StringIO()
    csv.writer(text).writerows([row, row[:1] + ["OTHER LLC", ""] + row[3:]])
    return httpx.Response(200, text=text.getvalue(), headers=STAMP)


ASKED: list[str] = []


def colorado(request: httpx.Request) -> httpx.Response:
    ASKED.append(request.url.params["$query"])
    columns = [f"our_{name}" for name, _ in rental_licences.REGISTERS["CO"].columns]
    rows = [
        ["Acme Homes LLC", "Real Estate Company - Employing", "7", "Expired", "", "01/02/2019"],
        ["Acme Homes, Inc.", "Real Estate Company - Employing", "8", "Active", "", "01/02/2019"],
        ["Bigacme Homes LLC", "Real Estate Company - Employing", "9", "Active", "", "01/02/2019"],
    ]
    text = io.StringIO()
    csv.writer(text).writerows(
        [columns, *([*row, "Denver", "CO", "80201", "https://example.gov/8"] for row in rows)]
    )
    return httpx.Response(200, text=text.getvalue(), headers=STAMP)


async def ask(settings: Settings, answer: Any, **options: Any) -> dict[str, Any]:
    http = HttpGateway(settings, transport=httpx.MockTransport(answer), resolve_dns=False)
    try:
        result = await call_adapter(RentalManagersAdapter(http), "licences.search", options)
    finally:
        await http.close()
    data: dict[str, Any] = result.data
    return data


def found(data: dict[str, Any]) -> list[tuple[str, str, bool]]:
    return [(row["number"], row["match"], row["current"]) for row in data["licences"]]


async def test_virginia_firms_are_matched_on_whole_words(settings: Settings) -> None:
    data = await ask(settings, virginia, state="Virginia", name="Acme Rental Homes, LLC")
    # The lapsed licence comes after the current one of the same name.
    assert found(data) == [
        ("0001", "same name", True),
        ("0104", "same name", False),
        ("0002", "name holds these words", True),
    ]
    row = data["licences"][0]
    assert (row["expires"], row["issued"], row["city"]) == ("2099-03-31", "1990-03-08", "Richmond")
    assert data["publisher_updated"] == "2026-12-22"
    assert any("does not show that the firm manages rentals" in note for note in data["notes"])


async def test_firms_of_a_city_are_listed_without_people(settings: Settings) -> None:
    data = await ask(settings, virginia, state="VA", city="Richmond")
    assert [row["number"] for row in data["licences"]] == ["0001", "0003", "0104"]
    assert data["private_names_left_out"] == 1 and "SMITH" not in str(data)


async def test_a_miss_says_that_it_proves_nothing(settings: Settings) -> None:
    data = await ask(settings, virginia, state="VA", name="Nowhere Homes")
    assert data["licences"] == [] and "does not show" in data["notes"][0]


async def test_florida_firms_are_found_by_their_other_name(settings: Settings) -> None:
    data = await ask(settings, florida, state="FL", name="Acme Stays")
    assert found(data) == [("CQ12", "same name", True)]
    row = data["licences"][0]
    assert (row["kind"], row["expires"]) == ("Real Estate Corporation", "2028-03-31")


async def test_a_portal_is_asked_for_the_words_of_the_name(settings: Settings) -> None:
    ASKED.clear()
    data = await ask(settings, colorado, state="CO", name="O'Acme Homes", city="O'Fallon")
    assert data["licences"] == []
    assert "upper(entityname) like '%ACME%'" in ASKED[0] and "= 'O''FALLON'" in ASKED[0]
    data = await ask(settings, colorado, state="CO", name="Acme Homes")
    assert found(data) == [("8", "same name", True), ("7", "same name", False)]
    assert data["licences"][0]["record_url"] == "https://example.gov/8"


async def test_too_many_rows_ask_for_a_narrower_search(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rental_licences, "_MOST_ROWS", 2)
    with pytest.raises(InvalidOptions, match="Add a name or a city"):
        await ask(settings, colorado, state="CO", name="Acme")


@pytest.mark.parametrize("state", list(rental_licences.REGISTERS))
@pytest.mark.parametrize("text", ["<html>Sign in</html>", "", '{"error": true}', "a,b\n1,2\n"])
async def test_another_reply_is_an_error(settings: Settings, state: str, text: str) -> None:
    with pytest.raises(UpstreamError):
        await ask(settings, lambda _: httpx.Response(200, text=text), state=state, name="Acme")


async def test_a_list_without_rows_is_an_error(settings: Settings) -> None:
    with pytest.raises(UpstreamError):
        await ask(
            settings,
            lambda _: httpx.Response(200, text=virginia_file([])),
            state="VA",
            name="Acme",
        )


@pytest.mark.parametrize(
    "options",
    [
        {"state": "VA"},
        {"state": "GA", "name": "Acme"},
        {"state": "TX", "city": "Austin"},
        {"state": "VA", "name": "& -"},
    ],
)
async def test_searches_that_cannot_be_answered_are_refused(
    settings: Settings, options: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        await ask(settings, virginia, **options)


@pytest.mark.parametrize(
    ("status", "current"),
    [("Current, Active", True), ("Delinquent, Active", False), ("Denied", False), ("", True)],
)
def test_a_delinquent_or_denied_licence_is_not_current(status: str, current: bool) -> None:
    licence = rental_licences.Licence(
        name="Acme Homes LLC",
        also="",
        kind="Firm",
        number="1",
        status=status,
        expires="2099-01-01",
        issued=None,
        city="",
        state="FL",
        zip="",
        record_url="",
    )
    assert rental_licences.is_current(licence, "2026-12-26") is current


async def test_x8_a_licence_is_not_a_count_of_homes(settings: Settings) -> None:
    http = HttpGateway(settings, transport=httpx.MockTransport(virginia), resolve_dns=False)
    try:
        result = await call_adapter(
            RentalManagersAdapter(http), "licences.search", {"state": "VA", "name": "Acme"}
        )
    finally:
        await http.close()
    for item in result.primitives:
        assert "does not show that the firm manages rentals, or how many" in item.summary
        assert ("not current" in item.summary) is not item.attributes["current"]
    assert {item.attributes["current"] for item in result.primitives} == {True, False}
