"""Replay published routing scores against the local API without contacting any publisher."""

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from pergamon.app import create_app

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from evaluate_routing import evaluate  # noqa: E402


def test_published_routing_results_match_registry(settings):
    scores = json.loads((ROOT / "docs/routing-evaluation.json").read_text())
    with TestClient(create_app(settings)) as client:
        for name in ("field", "blind", "specialist"):
            actual = evaluate(client, ROOT / "scripts" / f"discovery_{name}.json")
            assert [r.model_dump() for r in actual] == scores[name]["questions"]
            supported = [r for r in actual if r.expected != ["none"]]
            unsupported = [r for r in actual if r.expected == ["none"]]
            assert len(supported) == scores[name]["supported"]
            assert len(unsupported) == scores[name]["unsupported"]
            assert sum(r.rank == 1 for r in supported) == scores[name]["top1"]
            assert sum(bool(set(r.results[:3]) & set(r.expected)) for r in supported) == (
                scores[name]["top3"]
            )
            assert sum(not r.results for r in unsupported) == scores[name]["abstained"]
