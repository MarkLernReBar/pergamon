"""The go-to-market source inventory must keep fitting the record kinds we ship."""

from __future__ import annotations

import copy
import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "research/scripts/check_gtm_sources.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_gtm_sources", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


inventory = _load()


def test_every_source_fits_the_schema() -> None:
    assert inventory.check(inventory.load()) == []


def test_the_page_matches_the_inventory() -> None:
    page = inventory.PAGE.read_text(encoding="utf-8")
    assert page == inventory.render(inventory.load()), "run check_gtm_sources.py --write"


def _documented_company_source(data: dict[str, Any]) -> dict[str, Any]:
    """Any entry will do, so building a source and removing it never breaks these tests."""
    return next(
        row
        for row in data["sources"]
        if row["evidence"] == "documented" and row["operations"][0]["kind"] == "organization"
    )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"kind": "company"}, "unknown record kind"),
        ({"fields": {"name": "n", "phone": "p"}}, "has no field 'phone'"),
        ({"fields": {"website": "w"}}, "needs 'name'"),
        ({"identifiers": {"CAGE code": "c"}}, "is not snake_case"),
        ({"sample": {"other": "x"}, "fields": {"name": "n"}}, "sample has no field 'n'"),
    ],
)
def test_a_mapping_that_does_not_fit_is_reported(change: dict[str, Any], message: str) -> None:
    data = copy.deepcopy(inventory.load())
    source = _documented_company_source(data)
    source["operations"][0] |= change
    assert any(message in problem for problem in inventory.check(data))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"id": "sec"}, "already exists"),
        ({"integration": "extend:nobody"}, "cannot extend"),
        ({"integration": "route:sec:nothing"}, "is not installed"),
        ({"facts": ["nothing"]}, "unknown fact"),
        ({"closes": ["nothing"]}, "unknown gap"),
        ({"evidence": "live"}, "needs a sample"),
    ],
)
def test_a_source_that_does_not_fit_is_reported(change: dict[str, Any], message: str) -> None:
    data = copy.deepcopy(inventory.load())
    _documented_company_source(data).update(change)
    assert any(message in problem for problem in inventory.check(data))
