from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.http import HttpGateway
from pergamon.providers.government import USAspendingAdapter, USAspendingSearchOptions


async def test_grants_of_one_program_name_the_program(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["filters"]["program_numbers"] == ["93.224"]
        assert "Assistance Listings" in body["fields"]
        listings = [
            {"cfda_number": "93.224", "cfda_program_title": "OLD NAME OF THE PROGRAM"},
            {"cfda_number": "93.224", "cfda_program_title": "HEALTH CENTER PROGRAM"},
            {"cfda_number": "93.527", "cfda_program_title": "GRANTS FOR NEW SERVICES"},
        ]
        row = {"Award ID": "H80CS00000", "Assistance Listings": listings}
        rows = [row, {"Award ID": "H80CS00001"}]
        return httpx.Response(200, json={"results": rows, "page_metadata": {"hasNext": False}})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        result = await call_adapter(
            USAspendingAdapter(http),
            "awards.search",
            {
                "award_type_codes": ["02", "03", "04", "05"],
                "assistance_listings": ["93.224"],
            },
        )
    finally:
        await http.close()
    first, second = result.data["awards"]
    assert first["Assistance Listings"] == [
        {"number": "93.224", "program": "HEALTH CENTER PROGRAM"},
        {"number": "93.527", "program": "GRANTS FOR NEW SERVICES"},
    ]
    assert "Assistance Listings" not in second


def test_a_program_number_has_five_characters() -> None:
    with pytest.raises(ValidationError):
        USAspendingSearchOptions(assistance_listings=["health centers"])
