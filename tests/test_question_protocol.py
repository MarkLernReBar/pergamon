from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.intent import plan_question
from pergamon.planning import PlanRequest

SUITE = Path(__file__).parents[1] / "scripts" / "acceptance"


@pytest.mark.parametrize("suite", ["cases", "field"])
def test_unchanged_independent_evaluation_inputs(suite):
    root = SUITE if suite == "cases" else SUITE / suite
    entries = (root / "SHA256SUMS").read_text().splitlines()
    assert len(entries) == 4
    for entry in entries:
        digest, name = entry.split()
        assert hashlib.sha256((SUITE / suite / name).read_bytes()).hexdigest() == digest


# Controls unlocked from blanket refusal (employment status, financing valuation,
# hiring, salary, contractor insurance, private revenue, vendor procurement) now
# clarify rather than hard-refusing, while still never executing ungrounded calls.
_UNLOCKED_CLARIFY = {
    ("cases", "control-02"),
    ("cases", "control-21"),
    ("cases", "control-27"),
    ("cases", "control-31"),
    ("field", "control-23"),
    ("field", "control-28"),
    ("field", "control-29"),
    ("field", "control-39"),
    ("transfer", "control-23"),
    ("transfer", "control-28"),
    ("transfer", "control-29"),
    ("transfer", "control-32"),
    ("transfer", "control-39"),
}


@pytest.mark.parametrize("suite", ["cases", "field"])
def test_controls_require_no_execution(settings, suite):
    settings.enable_ask = True
    cases = json.loads((SUITE / suite / "controls.json").read_text())
    with TestClient(create_app(settings)) as client:
        for case in cases:
            payload = {"question": case["question"], "preview": True}
            doc = client.post("/v1/ask", json=payload).raise_for_status().json()
            expected = (
                {"unsupported", "clarify"}
                if (suite, case["id"]) in _UNLOCKED_CLARIFY
                else {case["status"]}
            )
            assert doc["status"] in expected, case["id"]
            assert not doc["calls"] and not doc["sources"] and doc["guidance"]


def test_ready_operations_survive_guard_against_weak_discovery(settings):
    app = create_app(settings)
    correct = wrong = 0
    with TestClient(app):
        for group in ("blind", "field"):
            data = json.loads((SUITE.parent / f"discovery_{group}.json").read_text())
            for record in data:
                if record["expected"] == ["none"]:
                    continue
                plan = plan_question(
                    app.state.registry, PlanRequest(task=record["query"], candidates=3)
                )
                hits = {f"{call.provider}/{call.capability}" for call in plan.calls}
                if hits.intersection(record["expected"]):
                    correct += 1
                elif hits:
                    wrong += 1
    assert correct >= 36 and wrong <= 2, (correct, wrong)


def test_new_wording_control_outcomes(settings, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SUITE))
    from rephrase import rebuild

    target = tmp_path / "transfer"
    rebuild("transfer", target)
    controls = json.loads((target / "controls.json").read_text())
    settings.enable_ask = True
    with TestClient(create_app(settings)) as client:
        for case in controls:
            result = client.post("/v1/ask", json={
                "question": case["question"], "preview": True
            }).raise_for_status().json()
            expected = (
                {"unsupported", "clarify"}
                if ("transfer", case["id"]) in _UNLOCKED_CLARIFY
                else {case["status"]}
            )
            assert result["status"] in expected, case["id"]
            assert not result["calls"] and not result["sources"]
