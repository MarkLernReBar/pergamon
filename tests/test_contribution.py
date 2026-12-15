"""Offline checks use the installed adapter contracts, including generated workflow calls."""

import importlib
import json
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def checker(monkeypatch):
    async def offline(*args, **kwargs):
        pytest.fail("The contribution validator attempted a network request.")

    monkeypatch.setattr(httpx.AsyncClient, "send", offline)
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    monkeypatch.syspath_prepend(str(ROOT / "scripts/acceptance"))
    return importlib.import_module("check_contribution")


def test_recipe_and_gallery_calls_have_attribution(checker, capsys):
    recipe = ROOT / "docs/recipes/texas-internet.json"
    assert checker.main(["recipe", str(recipe)]) == 0
    text = capsys.readouterr().out
    assert "attribution" in text and "socrata" in text
    assert checker.main(["gallery", str(ROOT / "docs/assets/recipes.json")]) == 0
    text = capsys.readouterr().out
    assert "ashby" in text and "crm-migration" in text


def test_invalid_monitor_in_gallery_returns_a_concrete_error(checker, capsys, tmp_path):
    call = {"provider": "unknown-source", "capability": "jobs.list", "options": {}}
    recipe = {"workflow": "monitor", "inputs": {"calls": [call]}}
    entry = {"id": "one", "title": "Test", "summary": "An employer board", "recipe": recipe}
    path = tmp_path / "gallery.json"
    path.write_text(json.dumps(entry))
    assert checker.main(["gallery", str(path)]) == 1
    assert "unknown-source" in capsys.readouterr().out
    path.write_text(json.dumps({**recipe, "preview": False}))
    assert checker.main(["recipe", str(path)]) == 1
    assert "preview" in capsys.readouterr().out


def test_manifest_attribution_and_mapping(checker, tmp_path, capsys):
    source = ROOT / "src/pergamon/manifests/ares-cz.json"
    assert checker.main(["manifest", str(source)]) == 0
    manifest = json.loads(source.read_bytes())
    manifest.pop("attribution", None)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    assert checker.main(["manifest", str(path)]) == 1
    assert "attribution" in capsys.readouterr().out
    assert checker.main(["mapping", "gleif"]) == 0
    assert "lei-records.parents" in capsys.readouterr().out
