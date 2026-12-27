from __future__ import annotations

import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.cli import main
from pergamon.config import Settings
from pergamon.taxonomy import categories, category_for, category_icon

ROOT = Path(__file__).resolve().parents[1]


def test_categories_cover_the_registry_and_task_cards() -> None:
    settings = Settings.model_construct()
    with TestClient(create_app(settings)) as client:
        providers = client.get("/v1/providers").json()["providers"]
    rows = json.loads((ROOT / "docs/assets/categories.json").read_text())
    names = {category.name for category in categories()}
    assert len(names) == len(rows) == 20
    assert {row["name"] for row in rows} == names
    assert sum(row["provider_count"] for row in rows) == len(providers)
    assert sum(row["operation_count"] for row in rows) == sum(
        len(provider["capabilities"]) for provider in providers
    )
    assert all(provider["category"] in names for provider in providers)
    assert category_for("allbiz") == "Business & contacts"
    assert category_for("npi") == "Health & medicine"
    assert category_for("portal-data-ha-or-th") == "Data catalogs"
    assert category_icon("Health & medicine") == "health"
    tasks = json.loads((ROOT / "docs/assets/tasks.json").read_text())
    source_categories = {provider["id"]: provider["category"] for provider in providers}
    for task in tasks:
        lead = task["providers"][0]
        category = source_categories[lead]
        assert all(
            source_categories[provider] == category for provider in task["providers"]
        ), task["id"]


async def test_categories_api_exposes_counts_categories_and_keywords(settings) -> None:
    app = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/v1/categories")
        providers = await client.get("/v1/providers")
        health_providers = await client.get("/v1/providers", params={"category": "health"})
        detail = await client.get("/v1/providers/crossref")
    assert response.status_code == 200
    rows = response.json()
    assert len(rows) == 20
    health = next(row for row in rows if row["name"] == "Health & medicine")
    assert health["provider_count"] == 16
    assert "clinicaltrials" in health["sample_providers"]
    assert health["keywords"]
    assert sum(row["provider_count"] for row in rows) == len(providers.json()["providers"])
    assert {item["id"] for item in health_providers.json()["providers"]} == {
        "clinicaltrials",
        "cms-care-compare",
        "cms-hospital-affiliations",
        "cms-hospitals",
        "cms-open-payments",
        "cms-ownership",
        "cms-provider-metrics",
        "dailymed",
        "fda-device-registrations",
        "health-record-systems",
        "hrsa-health-centers",
        "hrsa-340b",
        "fda-inspections",
        "npi",
        "openfda",
        "who-gho",
    }
    assert detail.json()["category"] == "Research & academia"


def test_categories_cli_and_provider_filter(capsys) -> None:
    assert main(["categories", "health"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [row["name"] for row in rows] == ["Health & medicine"]
    assert main(["providers", "--category", "health"]) == 0
    output = capsys.readouterr().out.splitlines()
    assert output and all("Health & medicine" in line for line in output)
    assert any(line.startswith("npi\t") for line in output)
