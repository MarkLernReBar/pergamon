"""Part 135 operators from the FAA's Excel list."""

from __future__ import annotations

import io
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from openpyxl import Workbook
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import charter_operators
from pergamon.providers.charter_operators import _COLUMNS, CharterOperatorsAdapter

ROWS = [
    ("135", "AA01", "ACMA", "Acme Air, LLC", "PC-12-47E", "N1AB", "1"),
    ("121/135", "AA01", "ACMA", "Acme Air, LLC", "PC-12/45", "N2AB Exclusive Use", 2),
    (135, "AA01", "ACMA", "Acme Air, LLC", "CE-208-B", "N3AB", "3"),
    # The same aircraft again.
    ("135", "AA01", "ACMA", "Acme Air, LLC", "CE-208-B", "N3AB", "3"),
    ("135", "AA02", "ELMA", "Elm Helicopters Inc", "BHT-407-407", "N4AB", "4"),
    ("135", "AA02", "NONE", "Oak Aviation Inc", None, None, None),
    ("135", "AA03", "PERS", "SAMPLE, ROBERT J", "CE-172", "N5AB", "5"),
]


def book(rows: list[tuple[Any, ...]], heading: tuple[str, ...] = _COLUMNS) -> bytes:
    made = Workbook()
    made.active.append(heading)
    for row in rows:
        made.active.append(row)
    packed = io.BytesIO()
    made.save(packed)
    return packed.getvalue()


async def ask(settings: Settings, content: bytes, **options: Any) -> dict[str, Any]:
    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.faa.gov"
        return httpx.Response(
            200, content=content, headers={"last-modified": "Mon, 21 Dec 2026 10:00:00 GMT"}
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(answer), resolve_dns=False)
    try:
        adapter = CharterOperatorsAdapter(settings, http)
        data: dict[str, Any] = (await call_adapter(adapter, "operators.search", options)).data
        return data
    finally:
        await http.close()


@pytest.fixture(autouse=True)
def short_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(charter_operators, "_LEAST_OPERATORS", 3)


async def test_operators_are_ranked_by_their_own_aircraft(settings: Settings) -> None:
    data = await ask(settings, book(ROWS))
    assert [(row["operator"], row["aircraft"]) for row in data["operators"]] == [
        ("Acme Air, LLC", 3),
        ("Elm Helicopters Inc", 1),
        ("Oak Aviation Inc", 0),
    ]
    assert data["operators"][0]["certified_for"] == ["Part 121", "Part 135"]
    assert data["operators"][0]["tail_numbers"] == ["N1AB", "N2AB", "N3AB"]
    assert (data["list_published"], data["private_people_left_out"]) == ("2026-12-21", 1)
    assert "ROBERT" not in str(data)


async def test_a_model_counts_only_its_own_aircraft(settings: Settings) -> None:
    data = await ask(settings, book(ROWS), model="pc12", min_aircraft=2)
    assert [row["aircraft_of_this_model"] for row in data["operators"]] == [2]
    assert data["operators"][0]["aircraft"] == 3


@pytest.mark.parametrize(
    ("options", "names"),
    [
        ({"tail_number": "4ab"}, ["Elm Helicopters Inc"]),
        ({"name": "oak"}, ["Oak Aviation Inc"]),
        ({"max_aircraft": 0}, ["Oak Aviation Inc"]),
        ({"limit": 1, "offset": 1}, ["Elm Helicopters Inc"]),
        ({"name": "nobody"}, []),
    ],
)
async def test_filters(settings: Settings, options: dict[str, Any], names: list[str]) -> None:
    data = await ask(settings, book(ROWS), **options)
    assert [row["operator"] for row in data["operators"]] == names


@pytest.mark.parametrize(
    "content",
    [
        b"<html>Sorry</html>",
        book(ROWS, ("CFR", "CHDO", "DSGN", "Operator", "Model", "Tail", "Serial")),
        book([]),
        book(ROWS[:1]),
    ],
)
async def test_another_file_is_an_error(settings: Settings, content: bytes) -> None:
    with pytest.raises(UpstreamError):
        await ask(settings, content)


async def test_a_range_that_cannot_be_met_is_refused(settings: Settings) -> None:
    with pytest.raises(ValidationError):
        await ask(settings, b"", min_aircraft=5, max_aircraft=2)
