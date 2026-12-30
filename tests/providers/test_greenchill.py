from __future__ import annotations

from typing import Any

import httpx
import pytest

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.epa_facilities import EpaFacilitiesAdapter
from pergamon.providers.greenchill import GreenChill, GreenChillStores


def store(company: str, city: str, state: str, level: str = "Platinum") -> dict[str, Any]:
    return {
        "attributes": {
            "Supermarket": company,
            "StoreNo": "17",
            "StreetAddress": "1 Example Road",
            "City": f" {city}",
            "State": state,
            "ZipCode": "60007",
            "CertificationLevel": level,
            "YearsofCertification": 5,
        }
    }


STORES = [
    store("Example Foods", "Springfield", "IL"),
    store("Example Foods", "Peoria", "IL", "Gold"),
    store("Sample's Market", "Springfield", "OH", "Silver"),
]


async def ask(settings: Settings, answer: Any, **options: Any) -> Any:
    def serve(request: httpx.Request) -> httpx.Response:
        about = {"editingInfo": {"dataLastEditDate": 1_721_853_269_774}}
        return httpx.Response(200, json=answer if "/query" in request.url.path else about)

    http = HttpGateway(settings, transport=httpx.MockTransport(serve), resolve_dns=False)
    try:
        return await GreenChill(http).search(GreenChillStores(**options))
    finally:
        await http.close()


async def test_certified_stores_by_place_and_chain(settings: Settings) -> None:
    answer = {"features": STORES}
    result = await ask(settings, answer, state="Illinois", limit=1)
    data = result.data
    assert [item.name for item in result.primitives] == ["Example Foods"]
    assert (data["total"], data["count"], data["as_of"]) == (2, 1, "2024-07-24")
    assert data["companies"] == [{"company": "Example Foods", "certified_stores": 2}]
    assert data["stores"][0]["city"] == "Peoria"
    assert "voluntary" in data["note"]
    data = (await ask(settings, answer, company="samples", city="springfield")).data
    assert [row["level"] for row in data["stores"]] == ["Silver"]
    assert (await ask(settings, answer, level="Gold")).data["total"] == 1


@pytest.mark.parametrize(
    "answer",
    [
        {"error": {"code": 400}},
        {"features": []},
        {"features": [{"attributes": {"Name": "x"}}]},
        {"features": STORES, "exceededTransferLimit": True},
        [],
    ],
)
async def test_a_foreign_answer_raises(settings: Settings, answer: Any) -> None:
    with pytest.raises(UpstreamError):
        await ask(settings, answer)


def test_the_list_is_a_capability_of_the_epa_source() -> None:
    capabilities = EpaFacilitiesAdapter.describe(object.__new__(EpaFacilitiesAdapter)).capabilities
    assert "greenchill_stores.search" in {one.id for one in capabilities}
