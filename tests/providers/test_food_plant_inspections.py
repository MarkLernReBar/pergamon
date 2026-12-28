"""Offline contract and parser tests for food-plant-inspections (USDA FSIS + openFDA)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.food_plant_inspections import (
    FSIS_MPI_CSV_URL,
    FoodPlantInspectionsAdapter,
)

FSIS_SAMPLE_CSV = "\n".join(
    [
        (
            "establishment_id,establishment_number,establishment_name,duns_number,street,"
            "city,state,zip,phone,grant_date,activities,dbas,district,circuit,size,latitude,"
            "longitude,county,fips_code"
        ),
        (
            '124583,M45208+V45208,"Birch Lockers, LLC",,415 Plaza Dr ,West Point,NE,68788,'
            "(402) 555-0101,11/3/2017,Meat Processing; Meat Slaughter,,15,1528,Very Small,"
            "41.85,-96.70,Cuming County,31039"
        ),
        (
            '9885,M33886+P33886,"Elmbrook Foods, Inc.",,2545 E. Ozark Ave. ,Dakota City,NE,68731,'
            "(402) 555-0102,7/20/2021,Meat Processing; Poultry Processing,"
            "Elmbrook Fresh Meats; EBP,15,1528,Large,42.41,-96.41,Dakota County,31043"
        ),
        (
            '5112,M1234+P1234,"Oakvale Poultry Co.",,100 Mill Rd,Springdale,AR,72764,'
            "(479) 555-0100,01/15/2020,Poultry Slaughter; Poultry Processing,"
            "Oakvale Farms,35,3501,Small,36.18,-94.12,Washington County,05143"
        ),
    ]
)

OPENFDA_RECALL_JSON: dict[str, Any] = {
    "meta": {"results": {"skip": 0, "limit": 20, "total": 1}},
    "results": [
        {
            "recall_number": "F-0363-2025",
            "recalling_firm": "Elmbrook Foods, Inc.",
            "city": "Dakota City",
            "state": "NE",
            "status": "Terminated",
            "classification": "Class II",
            "report_date": "20250614",
            "reason_for_recall": "Potential contamination with Listeria monocytogenes.",
            "product_description": "Frozen breaded chicken strips, 12 lb case",
        }
    ],
}


def recall(firm: str, state: str, number: str) -> dict[str, str]:
    row = OPENFDA_RECALL_JSON["results"][0]
    return row | {"recalling_firm": firm, "state": state, "city": "Reno", "recall_number": number}


async def test_a_recall_is_a_candidate_for_a_plant(settings: Settings, json_transport) -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.url.host == "www.fsis.usda.gov":
            return httpx.Response(200, text=FSIS_SAMPLE_CSV)
        if request.url.host == "api.fda.gov":
            return httpx.Response(200, json=OPENFDA_RECALL_JSON)
        return httpx.Response(404)

    http = HttpGateway(settings, transport=json_transport(handler), resolve_dns=False)
    adapter = FoodPlantInspectionsAdapter(settings, http)
    try:
        res = await call_adapter(
            adapter,
            "establishments.search",
            {"company_name": "Elmbrook", "state": "Nebraska", "limit": 10},
        )
        assert res.data["total_matches"] == 1
        assert res.data["recall_count"] == 1
        est = res.data["establishments"][0]
        assert est["establishment_number"] == "M33886+P33886"
        assert est["company"] == "Elmbrook Foods, Inc."
        assert est["city"] == "Dakota City"
        assert est["state"] == "NE"
        assert est["grant_date"] == "2021-07-20"
        assert est["activities"] == ["Meat Processing", "Poultry Processing"]
        assert est["recall_candidate_count"] == 1
        assert est["recall_candidates"] == [
            {
                "recall_number": "F-0363-2025",
                "company": "Elmbrook Foods, Inc.",
                "name_match": "same",
                "firm_place": "same city",
                "report_date": "2025-06-14",
                "recall_reason": "Potential contamination with Listeria monocytogenes.",
            }
        ]
        assert "by name only" in res.data["note"] and "USDA runs the recalls" in res.data["note"]
        assert est["source_url"] == FSIS_MPI_CSV_URL
        assert "@" not in str(est)
        assert len(res.primitives) == 2
        assert {p.kind for p in res.primitives} == {"organization", "observation"}
        assert FSIS_MPI_CSV_URL in res.source_urls
        assert any("api.fda.gov/food/enforcement.json" in u for u in res.source_urls)
    finally:
        await http.close()


async def test_fsis_state_only_and_openfda_404_handled_cleanly(
    settings: Settings, json_transport
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.fsis.usda.gov":
            return httpx.Response(200, text=FSIS_SAMPLE_CSV)
        return httpx.Response(
            404, json={"error": {"code": "NOT_FOUND", "message": "No matches found!"}}
        )

    http = HttpGateway(settings, transport=json_transport(handler), resolve_dns=False)
    adapter = FoodPlantInspectionsAdapter(settings, http)
    try:
        res = await call_adapter(
            adapter, "establishments.search", {"state": "NE", "activity": "Slaughter"}
        )
        assert res.data["total_matches"] == 1
        assert res.data["establishments"][0]["company"] == "Birch Lockers, LLC"
        # Nobody looked for recalls, which is not the same as none.
        assert res.data["recall_count"] is None
        assert res.data["establishments"][0]["recall_candidates"] is None
        assert "Recalls were not looked up" in res.data["note"]

        res_no_recall = await call_adapter(
            adapter, "establishments.search", {"company_name": "Oakvale"}
        )
        assert res_no_recall.data["total_matches"] == 1
        assert res_no_recall.data["recall_count"] == 0
        assert res_no_recall.data["establishments"][0]["recall_candidates"] == []
    finally:
        await http.close()


async def ask(settings: Settings, fda: httpx.Response, **options: Any) -> dict[str, Any]:
    asked: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.fsis.usda.gov":
            return httpx.Response(200, text=FSIS_SAMPLE_CSV)
        asked.append(request.url)
        return fda

    transport = httpx.MockTransport(handler)
    http = HttpGateway(settings, transport=transport, resolve_dns=False)
    try:
        adapter = FoodPlantInspectionsAdapter(settings, http)
        data = (await call_adapter(adapter, "establishments.search", options)).data
    finally:
        await http.close()
    if asked:
        assert asked[0].params["sort"] == "report_date:desc"
        assert "state" not in asked[0].params["search"]
    return data


async def test_the_recall_of_another_company_is_never_tied_to_a_plant(settings: Settings) -> None:
    rows = [
        recall("Elmbrook Chocolate Company", "PA", "F-1"),
        recall("West Elmbrook Foods Market", "NE", "F-2"),
        recall("ELMBROOK FOODS LLC", "AR", "F-3"),
        recall("EBP", "NE", "F-4"),
    ]
    reply = {"meta": {"results": {"total": 130}}, "results": rows}
    data = await ask(settings, httpx.Response(200, json=reply), company_name="Elmbrook", limit=2)
    found = data["establishments"][0]["recall_candidates"]
    assert [(one["recall_number"], one["name_match"], one["firm_place"]) for one in found] == [
        ("F-3", "same_but_ending_or_short_form", "another state"),
        ("F-4", "trade_name", "same state"),
    ]
    assert data["recall_count"] == 130 and len(data["recalls"]) == 2
    assert "newest 4 of 130" in data["note"]


async def test_recalls_that_cannot_be_read_are_unknown_and_not_none(settings: Settings) -> None:
    for reply in (
        httpx.Response(200, json={"status": "ok"}),
        httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "No such page"}}),
    ):
        data = await ask(settings, reply, company_name="Elmbrook Foods Inc")
        # The name fits without its comma and dot.
        assert data["total_matches"] == 1 and data["establishments"][0]["name_match"] == "same"
        assert data["recall_count"] is None and data["recalls"] is None
        assert data["recalls_checked"] is False
        assert "they are unknown" in data["note"]


async def test_plants_come_in_pages(settings: Settings) -> None:
    fda = httpx.Response(500)
    data = await ask(settings, fda, state="NE", limit=1, offset=1)
    assert data["total_matches"] == 2 and data["returned_count"] == 1
    assert data["establishments"][0]["county"] == "Dakota County"


def test_food_plant_input_validation(settings: Settings) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    adapter = FoodPlantInspectionsAdapter(settings, http)
    model = adapter.capability("establishments.search").input_model
    with pytest.raises(ValidationError):
        model.model_validate({})
    with pytest.raises(ValidationError):
        model.model_validate({"state": "XX"})
    with pytest.raises(ValidationError):
        model.model_validate({"company_name": "&&"})
    with pytest.raises(ValidationError):
        model.model_validate({"state": "NE", "limit": 0})


async def test_food_plant_rejects_unreadable_fsis_reply(settings: Settings, json_transport) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok"})

    http = HttpGateway(settings, transport=json_transport(handler), resolve_dns=False)
    adapter = FoodPlantInspectionsAdapter(settings, http)
    try:
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, "establishments.search", {"state": "NE"})
    finally:
        await http.close()


async def test_pin_a_recall_reason_belongs_to_the_plant_or_stays_empty(settings: Settings) -> None:
    """The old field held the reason of any recall that the words of the search found."""
    plant = OPENFDA_RECALL_JSON["results"][0]
    own = await ask(
        settings, httpx.Response(200, json=OPENFDA_RECALL_JSON), company_name="Elmbrook"
    )
    assert own["establishments"][0]["recall_reason"] == plant["reason_for_recall"]
    assert own["recalls_checked"] is True
    other = {"meta": {"results": {"total": 1}}, "results": [recall("Elmbrook Candy", "PA", "F-1")]}
    data = await ask(settings, httpx.Response(200, json=other), company_name="Elmbrook")
    assert "recall_reason" in data["establishments"][0]
    assert data["establishments"][0]["recall_reason"] is None
    assert "recall_reason" in data["note"]


async def test_a_recall_in_another_city_gives_the_plant_no_reason(settings: Settings) -> None:
    """The company has the plant's name and state. The recall can still be of its other plant."""
    other = {
        "meta": {"results": {"total": 1}},
        "results": [recall("Elmbrook Foods, Inc.", "NE", "F-1")],
    }
    data = await ask(settings, httpx.Response(200, json=other), company_name="Elmbrook")
    plant = data["establishments"][0]
    assert plant["recall_reason"] is None
    assert "same state" in str(plant)
