from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import httpx

from pergamon.app import create_app
from pergamon.catalog import Catalog


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    )


async def test_catalog_covers_all_entries_and_statuses(settings) -> None:
    app = create_app(settings)
    async with _client(app) as client:
        response = await client.get("/v1/catalog/status")
        all_entries = await client.get("/v1/catalog?limit=200")
    counts = response.json()["status_counts"]
    assert sum(counts.values()) == 1100
    assert counts["available"] >= 34
    assert counts["paid_excluded"] == 103
    assert all_entries.json()["total"] == 1100
    assert len(all_entries.json()["entries"]) == 200


async def test_catalog_available_entries_point_to_real_providers(settings) -> None:
    app = create_app(settings)
    registry_ids = {adapter.provider_id for adapter in app.state.registry.all()}
    async with _client(app) as client:
        response = await client.get("/v1/catalog?status=available&limit=200")
    entries = response.json()["entries"]
    assert entries
    for entry in entries:
        assert entry["provider_id"] in registry_ids, entry["slug"]


async def test_catalog_distinguishes_configurable_and_paid(settings) -> None:
    app = create_app(settings)
    async with _client(app) as client:
        configurable = await client.get("/v1/catalog/data-cambridgema-gov")
        latvia = await client.get("/v1/catalog/data-gov-lv")
        assert latvia.json()["status"] == "available"
        assert latvia.json()["provider_id"] == "portal-data-gov-lv"
        paid = await client.get("/v1/catalog/fullenrich")
        search = await client.get("/v1/catalog?q=crossref")
    assert configurable.json()["status"] == "configurable"
    assert configurable.json()["provider_id"] == "socrata"
    assert paid.json()["status"] == "paid_excluded"
    assert paid.json()["provider_id"] is None
    slugs = {entry["slug"] for entry in search.json()["entries"]}
    assert {"crossref", "crossref-org"} <= slugs


RESEARCH_PLAN = Path(__file__).resolve().parents[1] / "research/data/provider_endpoint_plan.json"


def test_every_entry_has_a_unique_original_description() -> None:
    entries = Catalog.load().search(limit=2000).entries
    assert len(entries) == 1100
    descriptions = [entry.description for entry in entries]
    assert all(description.strip() for description in descriptions)
    assert len(set(descriptions)) == len(entries)
    for entry in entries:
        assert entry.url in entry.description, entry.slug
        assert "Pergamon" in entry.description, entry.slug


def test_packaged_catalog_matches_the_research_plan() -> None:
    rows = json.loads(RESEARCH_PLAN.read_text(encoding="utf-8"))
    entries = Catalog.load().search(limit=2000).entries
    assert len(rows) == 1100
    assert {row["slug"] for row in rows} == {entry.slug for entry in entries}
    from_plan = {row["slug"]: row for row in rows}
    for entry in entries:
        assert from_plan[entry.slug]["description"] == entry.description, entry.slug
        assert from_plan[entry.slug]["url"] == entry.url, entry.slug
    access = Counter(row["access"] for row in rows)
    assert access["include_free_or_public"] == 979
    assert access["include_free_registration"] == 17
    assert access["skip_paid"] == 103
    assert access["skip_non_data"] == 1
    assert len(set(row["description"] for row in rows)) == 1100


def test_research_directory_ships_no_scraped_snapshots() -> None:
    data = RESEARCH_PLAN.parent
    assert not (data / "providers.json").exists()
    assert not list(data.glob("*.csv"))
    assert not list(data.glob("*live*.json"))
    assert not (RESEARCH_PLAN.parents[1] / "reports").exists()
