"""Check the generated examples against the registry and the actual records API."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import ModuleType
from typing import get_args, get_origin

import httpx
import pytest

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.manifest import load_manifests
from pergamon.providers.factory import build_adapters
from pergamon.providers.lakehouse import (
    FAA_AIRCRAFT_PARQUET,
    FORM5500_PARQUET,
    HRSA_340B_PARQUET,
    OSHA_ITA_PARQUET,
)
from pergamon.providers.public_filings import STORE_FILE, FilingsStore
from pergamon.registry import ProviderRegistry
from pergamon.research import Evidence, RecordCall, RecordsRequest

ROOT = Path(__file__).resolve().parents[1]
ARTIFACT = ROOT / "docs/assets/providers.json"


@pytest.fixture
def exporter(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("export_explorer")


async def test_explorer_covers_every_registered_capability(exporter: ModuleType) -> None:
    settings = Settings.model_construct()
    http = HttpGateway(settings)
    try:
        registry = ProviderRegistry(build_adapters(settings, http))
        registered = {
            (adapter.provider_id, capability.id)
            for adapter in registry.all()
            for capability in adapter.descriptor.capabilities
        }
    finally:
        await http.close()

    sources = await exporter.directory()
    examples = [(s.id, op.id) for s in sources for op in s.operations]
    assert len(registered) == len(examples) == 3945
    assert len({provider for provider, _ in registered}) == len(sources) == 1875
    assert set(examples) == registered
    for source in sources:
        for op in source.operations:
            assert set(op.required) <= set(op.example) <= set(op.required + op.optional)


@pytest.mark.parametrize("personal", [False, True])
async def test_published_directory_is_reproducible(
    exporter: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, personal: bool
) -> None:
    if personal:
        for name, field in Settings.model_fields.items():
            key = f"PERGAMON_{name.upper()}"
            if get_origin(field.annotation) is dict:
                monkeypatch.setenv(key, json.dumps({"private": "https://personal.invalid"}))
            elif field.annotation is str or str in get_args(field.annotation):
                monkeypatch.setenv(key, "private-setting")
        (tmp_path / ".env").write_text(
            "PERGAMON_CONTACT_EMAIL=private@example.org\n"
            'PERGAMON_WORDPRESS_SITES={"private":"https://personal.invalid"}\n'
        )
        monkeypatch.chdir(tmp_path)
    sources = await exporter.directory()
    fresh = [source.model_dump(mode="json", exclude_none=True) for source in sources]
    assert fresh == json.loads(ARTIFACT.read_text()), "Explorer is stale. Run make catalog."
    assert "personal.invalid" not in json.dumps(fresh)


def _refuse_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"A preview must not contact {request.url}")


@pytest.mark.parametrize("configured", [False, True])
async def test_preview_enforces_published_requirements(
    exporter: ModuleType, monkeypatch: pytest.MonkeyPatch, configured: bool, tmp_path: Path
) -> None:
    sources = await exporter.directory()
    required = {m.id: m.auth.env for m in load_manifests() if m.auth and m.auth.required}
    required["edgar-snapshot"] = "PERGAMON_FILINGS_DIR"
    required["dol-form5500"] = "PERGAMON_LAKEHOUSE_DIR"
    required["osha-ita"] = "PERGAMON_LAKEHOUSE_DIR"
    required["lakehouse-table"] = "PERGAMON_LAKEHOUSE_DIR"
    required["faa-aircraft"] = "PERGAMON_LAKEHOUSE_DIR"
    required["hrsa-340b"] = "PERGAMON_LAKEHOUSE_DIR"
    required["sam-gov"] = "PERGAMON_SAM_API_KEY"
    required["sec"] = "PERGAMON_CONTACT_EMAIL"
    required["sec-fulltext"] = "PERGAMON_CONTACT_EMAIL"
    required["sec-form-d"] = "PERGAMON_CONTACT_EMAIL"
    required["sec-revenue-screens"] = "PERGAMON_CONTACT_EMAIL"
    assert {s.id: s.setting for s in sources if s.setting} == required
    for key in required.values():
        if configured:
            monkeypatch.setenv(key, "test-value")
        else:
            monkeypatch.delenv(key, raising=False)
    if configured:
        FilingsStore(tmp_path / STORE_FILE, create=True).close()
        (tmp_path / FORM5500_PARQUET).write_bytes(b"")
        (tmp_path / OSHA_ITA_PARQUET).write_bytes(b"")
        (tmp_path / FAA_AIRCRAFT_PARQUET).write_bytes(b"")
        (tmp_path / HRSA_340B_PARQUET).write_bytes(b"")
    settings = Settings.model_construct(
        contact_email="test@example.org" if configured else None,
        filings_dir=tmp_path if configured else None,
        lakehouse_dir=tmp_path if configured else None,
        sam_api_key="test-value" if configured else None,
        dol_api_key="test-value" if configured else None,
    )
    app = create_app(
        settings, http_transport=httpx.MockTransport(_refuse_network), resolve_dns=False
    )
    examples = [
        RecordCall(provider=s.id, capability=op.id, options=op.example)
        for s in sources
        for op in s.operations
    ]
    assert len(examples) == 3945
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        for start in range(0, len(examples), 20):
            request = RecordsRequest(calls=examples[start : start + 20], preview=True)
            response = await client.post("/v1/records", json=request.model_dump(mode="json"))
            assert response.status_code == 200, response.text
            result = Evidence.model_validate(response.json())
            rejected = False
            for call, source in zip(request.calls, result.sources, strict=True):
                assert source.call == call
                if not configured and call.provider in required:
                    assert source.status == "error"
                    assert source.error and source.error.code == "provider_not_configured"
                    assert required[call.provider] in source.error.message
                    rejected = True
                else:
                    assert source.status == "ready", source
            assert result.status == ("failed" if rejected else "preview")


def test_task_cards_cover_the_registry_and_open_real_operations() -> None:
    from xml.etree import ElementTree

    from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

    class Task(BaseModel):
        model_config = ConfigDict(extra="forbid")
        id: str = Field(pattern=r"^[a-z0-9-]+$")
        title: str = Field(min_length=1)
        terms: str
        subjects: str | None = Field(default=None, min_length=1)
        providers: list[str] = Field(min_length=1)
        operation: str | None = None

    tasks = TypeAdapter(list[Task]).validate_json((ARTIFACT.parent / "tasks.json").read_bytes())
    sources = {p["id"]: p for p in json.loads(ARTIFACT.read_text())}
    icons = ElementTree.parse(ARTIFACT.parent / "symbols.svg")
    assert len({task.id for task in tasks}) == len(tasks)
    assert {key for task in tasks for key in task.providers} == set(sources)

    for task in tasks:
        primary = sources[task.providers[0]]
        category = primary["category"]
        icon = category.split()[0].lower()
        assert icons.find(f".//*[@id='{icon}']") is not None, task.id
        assert len(set(task.providers)) == len(task.providers)
        assert all(sources[key]["category"] == category for key in task.providers)
        if task.operation:
            assert task.operation in {op["id"] for op in primary["operations"]}, task.id


def test_published_registry_totals_match_the_executable_directory() -> None:
    sources = json.loads(ARTIFACT.read_bytes())
    providers = len(sources)
    operations = sum(len(provider["operations"]) for provider in sources)
    catalogs = sum(provider["id"].startswith("portal-") for provider in sources)
    specialists = providers - catalogs
    index = (ROOT / "docs/index.html").read_text()
    assert f"{providers:,} providers · {operations:,} operations" in index
    assert f"{specialists:,} specialist providers and {catalogs:,} open data catalogs" in index
    for path in ("README.md", "docs/free-sources.md"):
        text = (ROOT / path).read_text()
        assert f"{providers:,} providers and {operations:,} operations" in text
        assert f"{specialists:,} specialist providers" in text
        assert f"{catalogs:,} " in text
