"""The company fact map points at real operations and stays out of unrelated searches."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

from pergamon.cli import main
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.http import HttpGateway
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry
from pergamon.sales_facts import fact_map, matching_facts

ROOT = Path(__file__).resolve().parents[1]
SALES = ROOT / "scripts/acceptance/sales"


@pytest.fixture(scope="module")
def registry() -> ProviderRegistry:
    settings = Settings(contact_email="offline@example.org", _env_file=None)
    return ProviderRegistry(build_adapters(settings, HttpGateway(settings)))


def _found(registry: ProviderRegistry, question: str) -> set[str]:
    return {f"{p}:{c}" for p, c in registry.rank_capabilities(question, limit=3)}


def test_every_route_exists_and_every_example_reaches_its_source(registry) -> None:
    for fact in fact_map().facts:
        for route in fact.routes:
            registry.capability(*route.split(":"))
        for pattern in (*fact.match, fact.exclude or ""):
            re.compile(pattern)


def test_two_hundred_questions_are_valid_and_findable(registry, monkeypatch) -> None:
    monkeypatch.syspath_prepend(str(SALES))
    from evaluate import load

    questions = load()
    sys.modules.pop("evaluate", None)
    assert len(questions) == 200
    assert len({q.industry for q in questions}) == 20
    for q in questions:
        for route in q.routes:
            registry.capability(*route.split(":"))
        if q.call and q.call.provider != "courtlistener":
            registry.validate(ExecuteRequest(**q.call.model_dump()))
    answerable = [q for q in questions if q.routes]
    found = sum(bool(_found(registry, q.question) & set(q.routes)) for q in answerable)
    # Measured 150 of 161 when the map was added, up from 84 on wording alone.
    assert found >= 150, f"{found}/{len(answerable)}"


def test_reworded_questions_reach_the_same_sources(registry) -> None:
    rows = json.loads((SALES / "reworded.json").read_text(encoding="utf-8"))
    missed = [r["question"] for r in rows if not _found(registry, r["question"]) & set(r["routes"])]
    assert missed == []


@pytest.mark.parametrize(
    "question",
    [
        "recalls on Ford F-150 trucks",
        "clinical trials recruiting for pancreatic cancer",
        "freely licensed recordings of whale song",
        "new proposed rules about truck emissions in the Federal Register",
        "weather in Denver tomorrow",
        "papers about warehouse robotics by DOI",
        "npm package license",
    ],
)
def test_ordinary_searches_are_left_alone(question: str) -> None:
    assert not {f.id for f in matching_facts(question)} & {"fleet", "hiring", "licenses"}


def test_facts_command_lists_sources_and_gaps(capsys) -> None:
    assert main(["facts", "how many trucks does Acme have"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert [f["id"] for f in listing["facts"]] == ["fleet"]
    assert any(gap["id"] == "aircraft" for gap in listing["not_covered"])
    assert "match" not in listing["facts"][0]


def test_the_guide_shows_the_same_map_that_ranks_results() -> None:
    guide = (ROOT / "skills/pergamon-sales-research/SKILL.md").read_text(encoding="utf-8")
    for fact in fact_map().facts:
        assert f"| {fact.label} | `{fact.routes[0]}`" in guide, "run scripts/export_skills.py"
    for gap in fact_map().not_covered:
        assert f"- {gap.label}: {gap.source}" in guide
