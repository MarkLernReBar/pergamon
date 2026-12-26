"""Contractors by the permits that Austin issued to them."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.contracts import AdapterResult
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.licenses_sources import BusinessLicensesAdapter


def company(name: str | None, permits: int, homes: int = 0) -> dict[str, Any]:
    row = {"permits": str(permits), "new_homes": str(homes), "newest": "2026-12-01T00:00:00.000"}
    return row | ({"name": name} if name else {})


RANKED = [
    company(None, 50),
    company("Acme Builders, LLC ***MAIN***", 6, 6),
    company("Robert Sample", 5),
    company("ACME BUILDERS", 4, 1),
    company("Elm Homes Inc", 7, 90),
]
PERMIT = {
    "permit_number": "2026-1 BP",
    "contractor_company_name": "Acme Builders, LLC ***MAIN***",
    "issue_date": "2026-12-01T00:00:00.000",
    "work_class": "New",
    "housing_units": "1",
    "total_job_valuation": "0",
    "link": {"url": "https://abc.austintexas.gov/permit/1"},
}


async def ask(settings: Settings, answers: list[Any], **options: Any) -> tuple[AdapterResult, str]:
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url.params))
        body = answers[len(asked) - 1]
        if isinstance(body, str):
            return httpx.Response(200, text=body)
        return httpx.Response(200, json=body)

    http = HttpGateway(settings, transport=httpx.MockTransport(answer), resolve_dns=False)
    try:
        adapter = BusinessLicensesAdapter(http)
        return await call_adapter(adapter, "contractors.permits", options), asked[-1]
    finally:
        await http.close()


async def test_ways_to_write_one_company_are_joined(settings: Settings) -> None:
    result, asked = await ask(settings, [RANKED], work="new", zip_code="78701")
    data: Any = result.data
    assert [(row["contractor"], row["permits"]) for row in data["contractors"]] == [
        ("Acme Builders, LLC", 10),
        ("Elm Homes Inc", 7),
    ]
    assert data["permits_without_a_company"] == 50
    assert "Robert" not in str(data)
    assert "contractor_full_name" not in asked
    assert "applicant" not in asked


async def test_the_order_and_size_can_be_chosen(settings: Settings) -> None:
    result, _ = await ask(settings, [RANKED], sort="new_homes", limit=1)
    data: Any = result.data
    assert data["contractors"][0]["new_homes"] == 90
    assert (data["total"], result.page and result.page.next_cursor) == (2, "1")
    small, _ = await ask(settings, [RANKED], max_permits=7)
    assert small.data["total"] == 1


async def test_the_permits_of_one_contractor(settings: Settings) -> None:
    result, asked = await ask(
        settings, [[PERMIT]], contractor="Acme Bldrs", issued_from="2026-01-01"
    )
    data: Any = result.data
    assert data["permits"] == [
        {
            "permit_number": "2026-1 BP",
            "contractor": "Acme Builders, LLC",
            "issued": "2026-12-01",
            "work": "New",
            "homes_in_building": 1,
            "record_url": "https://abc.austintexas.gov/permit/1",
            "name_match": "same_but_ending_or_short_form",
        }
    ]
    assert "ACME" in asked and "candidate" in data["note"]


@pytest.mark.parametrize("answer", [{"error": True}, "<html>", [{"count": "1"}], [1]])
async def test_another_reply_is_an_error(settings: Settings, answer: Any) -> None:
    with pytest.raises(UpstreamError):
        await ask(settings, [answer])


@pytest.mark.parametrize(
    "options",
    [
        {"min_permits": 5, "max_permits": 1},
        {"issued_from": "2026-02-01", "issued_to": "2026-01-01"},
        {"city": "dallas"},
        {"city": "chicago", "sort": "new_homes"},
        {"contractor": "%%%"},
    ],
)
async def test_unclear_questions_are_refused(settings: Settings, options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await ask(settings, [], **options)


def contacts(number: str, *held: tuple[str, str]) -> dict[str, Any]:
    row: dict[str, Any] = {
        "permit_": number,
        "issue_date": f"2026-0{number}-01T00:00:00.000",
        "permit_type": "PERMIT - WRECKING/DEMOLITION",
        "street_number": number,
        "street_name": "EXAMPLE ST",
    }
    for place, (role, name) in enumerate(held, 1):
        row |= {f"contact_{place}_type": role, f"contact_{place}_name": name}
    return row


CHICAGO = [
    contacts(
        "1",
        ("OWNER", "ELM OWNER LLC"),
        ("GENERAL CONTRACTOR", "ACME BROS WRECKING INC"),
        ("CONTRACTOR-GENERAL CONTRACTOR", "ACME BROTHERS WRECKING, INC."),
        ("CONTRACTOR-ELECTRICAL", "VOLT ELECTRIC CO"),
    ),
    contacts("2", ("OWNER", "ELM OWNER LLC"), ("GENERAL CONTRACTOR", "ACME BROS WRECKING INC")),
    contacts("3", ("OWNER AS GENERAL CONTRACTOR", "ELM OWNER LLC")),
    contacts("4", ("MASON CONTRACTOR", "Zzyx Qwerton"), ("GENERAL CONTRACTOR", "Robert Sample")),
]


async def test_chicago_counts_a_permit_once_for_each_contractor(settings: Settings) -> None:
    result, asked = await ask(settings, [CHICAGO], city="chicago", work="demolition")
    data: Any = result.data
    assert [(row["contractor"], row["permits"]) for row in data["contractors"]] == [
        ("ACME BROS WRECKING INC", 2)
    ]
    assert data["contractors"][0]["newest_permit"] == "2026-02-01"
    assert data["permits_without_a_company"] == 1
    assert data["permits_of_names_that_can_be_a_person"] == 1
    assert "WRECKING" in asked
    assert "ELM" not in str(data) and "Sample" not in str(data) and "Zzyx" not in str(data)
    trade, _ = await ask(settings, [CHICAGO], city="chicago", permit="electrical")
    assert [row["contractor"] for row in trade.data["contractors"]] == ["VOLT ELECTRIC CO"]


async def test_chicago_lists_the_permits_of_a_contractor_and_not_of_an_owner(
    settings: Settings,
) -> None:
    result, asked = await ask(settings, [CHICAGO], city="chicago", contractor="Acme Bros. Wrecking")
    data: Any = result.data
    assert [row["permit_number"] for row in data["permits"]] == ["1", "2"]
    assert data["permits"][0]["address"] == "1 EXAMPLE ST"
    assert data["permits"][0]["name_match"] == "same_but_ending_or_short_form"
    assert "contact_15_name" in asked
    owner, _ = await ask(settings, [CHICAGO], city="chicago", contractor="Elm Owner")
    assert owner.data["permits"] == []


async def test_a_city_with_one_column_joins_the_spellings(settings: Settings) -> None:
    rows = [
        {"name": "B. & F. Constr Co", "permits": "2", "newest": "2026-03-01"},
        {"name": "B & F CONSTRUCTION", "permits": "3", "newest": "2026-04-01"},
        {"permits": "9", "newest": "2026-04-01"},
    ]
    result, asked = await ask(settings, [rows], city="new-york", work="demolition")
    data: Any = result.data
    assert [(row["contractor"], row["permits"]) for row in data["contractors"]] == [
        ("B & F CONSTRUCTION", 5)
    ]
    assert "Full+Demolition" in asked and "Initial+Permit" in asked
    assert "new_homes" not in data["contractors"][0]
    assert "New York City" in str(result.primitives[0])


@pytest.mark.parametrize(
    "options",
    [
        {"city": "mesa", "work": "demolition"},
        {"city": "new-york", "permit": "electrical"},
        {"city": "chicago", "zip_code": "60601"},
        {"city": "new-orleans", "property_class": "commercial"},
    ],
)
async def test_a_city_says_what_its_permits_do_not_show(
    settings: Settings, options: dict[str, Any]
) -> None:
    with pytest.raises(InvalidOptions, match="permits of"):
        await ask(settings, [], **options)


@pytest.mark.parametrize("city", ["chicago", "seattle"])
async def test_other_columns_are_an_error(settings: Settings, city: str) -> None:
    with pytest.raises(UpstreamError):
        await ask(settings, [[{"unknown": "1"}]], city=city)
