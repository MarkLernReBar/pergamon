"""Keep discovery, the published directory and the original receipts in agreement."""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter, ValidationError

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.operation_checks import OperationCheck, operation_check

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


@pytest.fixture(autouse=True)
def scripts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))


def test_directory_matches_the_latest_observed_sample_for_each_operation():
    from export_checks import INDEX, render

    assert INDEX.read_bytes() == render()
    directory = json.loads((DOCS / "assets/providers.json").read_bytes())
    checks = TypeAdapter(dict[str, OperationCheck]).validate_json(INDEX.read_bytes())
    operations = {
        f"{provider['id']}:{op['id']}": op.get("check")
        for provider in directory
        for op in provider["operations"]
    }
    assert len(checks) == 2831
    for key, row in checks.items():
        assert operations[key] == row.model_dump(mode="json")
        assert (DOCS / row.report).is_file()
    assert all(value is None for key, value in operations.items() if key not in checks)
    assert Counter((c.kind, c.status) for c in checks.values()) == {
        ("publisher", "passed"): 2822,
        ("publisher", "blocked"): 5,
        ("snapshot", "passed"): 3,
        ("local", "passed"): 1,
    }
    assert operation_check("new-contribution", "datasets.search") is None


def test_a_later_failure_supersedes_a_success_without_borrowing_another_operation():
    from export_checks import Sample, latest

    ok = Sample(
        provider="records",
        capability="lookup",
        status="passed",
        checked_at=datetime(2026, 12, 13, 9, tzinfo=UTC),
    )
    failed = ok.model_copy(
        update={"status": "failed", "checked_at": ok.checked_at.replace(hour=10)}
    )
    second = ok.model_copy(update={"capability": "search"})
    rows = [(DOCS / "later.json", failed), (DOCS / "early.json", ok), (DOCS / "other.json", second)]
    index = latest(rows)
    assert index["records:lookup"].status == "failed"
    assert index["records:lookup"].report == "later.json"
    assert index["records:search"].status == "passed"
    with pytest.raises(ValueError, match="Conflicting"):
        latest([*rows, (DOCS / "same.json", failed.model_copy(update={"status": "passed"}))])


def test_trials_retain_failures_and_require_actual_retrieval():
    from export_checks import Trial

    saved = (DOCS / "benchmarks/0.7/operation-trials.json").read_bytes()
    rows = TypeAdapter(list[Trial]).validate_json(saved)
    assert len({r.key for r in rows}) == 17
    assert {r.failure for r in rows if not r.passed} >= {
        "deadline_exceeded",
        "upstream_error",
        "verifier_count_mismatch",
        "test_path_not_found",
    }
    passed = next(r for r in rows if r.passed and r.mode == "publisher")
    for name, bad in (("records", 0), ("requests", 0), ("first_id_sha256", None), ("url", None)):
        with pytest.raises(ValidationError):
            Trial.model_validate({**passed.model_dump(), name: bad})
    snapshot = next(r for r in rows if r.passed and r.mode == "snapshot")
    with pytest.raises(ValidationError, match="Offline"):
        Trial.model_validate({**snapshot.model_dump(), "requests": 1})


@pytest.mark.parametrize(("release", "count"), [("0.8", 9), ("0.9", 8)])
def test_new_operation_trials_replay_the_examples_in_the_directory(monkeypatch, release, count):
    monkeypatch.syspath_prepend(str(ROOT / "scripts/acceptance"))
    from recheck_operations import INPUTS, TRIALS

    trials = TRIALS.validate_json(INPUTS[release].read_bytes())
    examples = {
        f"{p['id']}:{op['id']}": op["example"]
        for p in json.loads((DOCS / "assets/providers.json").read_bytes())
        for op in p["operations"]
    }
    assert len(trials) == len({t.key for t in trials}) == count
    for trial in trials:
        assert trial.mode == "publisher" and trial.passed and trial.http == 200
        assert trial.options == examples[trial.key]


def test_discovery_separates_local_settings_from_published_evidence():
    def no_requests(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected publisher request {request.url}")

    for contact in (None, "test@example.org"):
        settings = Settings.model_construct(contact_email=contact)
        with TestClient(
            create_app(settings, http_transport=httpx.MockTransport(no_requests), resolve_dns=False)
        ) as client:
            response = client.get("/v1/capabilities/search", params={"q": "data.sec.gov"})
            rows = {r["capability"]: r for r in response.raise_for_status().json()}
            assert rows["companies.get"]["check"]["status"] == "passed"
            fact = rows["financials.concept"]
            assert fact["check"]["status"] == "blocked"
            assert bool(fact.get("configuration_error")) == (contact is None)
            detail = client.get("/v1/providers/sec").raise_for_status().json()
            op = next(o for o in detail["capability_schemas"] if o["id"] == "financials.concept")
            assert op["check"] == fact["check"]
