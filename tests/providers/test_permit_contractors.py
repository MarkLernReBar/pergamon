"""Contractors by the permits that Austin issued to them."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.contracts import AdapterResult
from pergamon.errors import UpstreamError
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
        settings, [[{"permits": "1"}], [PERMIT]], contractor="o'acme", issued_from="2026-01-01"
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
        }
    ]
    assert "O%27%27ACME" in asked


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
        {"contractor": "%%%"},
    ],
)
async def test_unclear_questions_are_refused(settings: Settings, options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await ask(settings, [], **options)
