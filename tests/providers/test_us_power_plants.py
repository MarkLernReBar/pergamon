"""Offline unit and contract tests for us-power-plants (EIA ArcGIS FeatureServer)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.us_power_plants import USPowerPlantsAdapter

SAMPLE_FEATURES: list[dict[str, Any]] = [
    {
        "attributes": {
            "FID": 25,
            "Plant_Code": 1925,
            "Plant_Name": "Prairie Island",
            "Utility_ID": 13781,
            "Utility_Na": "Northern States Power Co - Minnesota",
            "sector_nam": "Electric Utility",
            "Street_Add": "1717 Wakonade Dr. East",
            "City": "Welch",
            "County": "Goodhue",
            "State": "Minnesota",
            "Zip": 55066,
            "PrimSource": "nuclear",
            "source_des": "Nuclear = 1040 MW",
            "tech_desc": "Nuclear",
            "Install_MW": 1186.2,
            "Total_MW": 1040.0,
            "Coal_MW": 0,
            "NG_MW": 0,
            "Nuclear_MW": 1040.0,
            "Solar_MW": 0,
            "Wind_MW": 0,
            "Hydro_MW": 0,
            "HydroPS_MW": 0,
            "Crude_MW": 0,
            "Bio_MW": 0,
            "Geo_MW": 0,
            "Bat_MW": 0,
            "Other_MW": 0,
            "Source": "EIA-860, EIA-860M and EIA-923",
            "Period": "202502",
            "Longitude": -92.6333,
            "Latitude": 44.622,
        }
    }
]


def _make_adapter(
    settings: Settings,
    handler: Any,
) -> tuple[USPowerPlantsAdapter, HttpGateway]:
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return USPowerPlantsAdapter(http), http


async def test_power_plants_search_normalizes_state_fuel_and_fields(settings: Settings) -> None:
    seen_wheres: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_wheres.append(request.url.params.get("where", ""))
        if request.url.params.get("returnCountOnly") == "true":
            return httpx.Response(200, json={"count": 5})
        return httpx.Response(200, json={"features": SAMPLE_FEATURES})

    adapter, http = _make_adapter(settings, handler)
    try:
        result = await call_adapter(
            adapter,
            "plants.search",
            {
                "state": "mn",
                "fuel_source": "nuclear",
                "min_capacity_mw": 500,
                "limit": 1,
                "offset": 0,
            },
        )
        assert result.data["total"] == 5
        assert result.data["returned"] == 1
        assert result.page.total == 5
        assert result.page.next_cursor == "1"
        plant = result.data["plants"][0]
        assert plant["plant_code"] == 1925
        assert plant["plant_name"] == "Prairie Island"
        assert plant["utility_name"] == "Northern States Power Co - Minnesota"
        assert plant["state"] == "Minnesota"
        assert plant["state_code"] == "MN"
        assert plant["zip_code"] == "55066"
        assert plant["primary_fuel"] == "nuclear"
        assert plant["net_capacity_mw"] == 1040.0
        assert plant["nameplate_capacity_mw"] == 1186.2
        assert plant["fuel_breakdown_mw"] == {"nuclear": 1040.0}
        assert "@" not in str(result.data)
        assert result.primitives[0].kind == "place"
        assert result.primitives[0].identifiers == {"eia_plant_code": "1925"}
        assert any("State = 'Minnesota'" in w for w in seen_wheres)
        assert any("LOWER(PrimSource) = 'nuclear'" in w for w in seen_wheres)
        assert any("Total_MW >= 500.0" in w for w in seen_wheres)
    finally:
        await http.close()


async def test_power_plants_fuel_aliases_and_validation(settings: Settings) -> None:
    seen_wheres: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_wheres.append(request.url.params.get("where", ""))
        if request.url.params.get("returnCountOnly") == "true":
            return httpx.Response(200, json={"count": 0})
        return httpx.Response(200, json={"features": []})

    adapter, http = _make_adapter(settings, handler)
    try:
        res = await call_adapter(
            adapter,
            "plants.search",
            {"fuel_source": "gas", "state": "Texas", "plant_name": "O'Brien"},
        )
        assert res.data["plants"] == []
        assert any("LOWER(PrimSource) = 'natural gas'" in w for w in seen_wheres)
        assert any("UPPER(Plant_Name) LIKE '%O''BRIEN%'" in w for w in seen_wheres)

        with pytest.raises(ValidationError):
            await call_adapter(adapter, "plants.search", {"state": "Atlantis"})
        with pytest.raises(ValidationError):
            await call_adapter(
                adapter, "plants.search", {"min_capacity_mw": 1000, "max_capacity_mw": 100}
            )
    finally:
        await http.close()


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(200, text="<html>Blocked</html>"),
        httpx.Response(200, json={"error": {"code": 400, "message": "Invalid"}}),
        httpx.Response(200, json={"unexpected": []}),
        httpx.Response(503, text="unavailable"),
    ],
)
async def test_power_plants_rejects_unreadable_answers(
    settings: Settings, reply: httpx.Response
) -> None:
    adapter, http = _make_adapter(
        settings,
        lambda _req: httpx.Response(
            reply.status_code, content=reply.content, headers=reply.headers
        ),
    )
    try:
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, "plants.search", {"state": "TX", "limit": 2})
    finally:
        await http.close()
