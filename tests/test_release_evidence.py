"""Verify the public aggregates from individual receipts without calling any publishers."""

import hashlib
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from pergamon.questions import AskRequest, Changes
from pergamon.tables import query_digest

ROOT = Path(__file__).resolve().parents[1]
SUITES = ROOT / "scripts" / "acceptance"
DATA = ROOT / "docs" / "benchmarks" / "0.4"
sys.path.insert(0, str(SUITES))
from additions import OPERATIONS, Check  # noqa: E402
from checks import load_suite  # noqa: E402
from questions import Receipt, summarize  # noqa: E402
from rephrase import rebuild  # noqa: E402


def verified_rows(suite, receipt):
    cases, controls, _ = load_suite(suite)
    rows = TypeAdapter(list[Receipt]).validate_python(receipt["results"])
    warm = TypeAdapter(list[Receipt]).validate_python(receipt["warm_results"])
    assert (
        receipt["suite_sha256"]
        == hashlib.sha256(
            (suite / "questions.json").read_bytes() + (suite / "controls.json").read_bytes()
        ).hexdigest()
    )
    assert receipt["assessment"] == "bound-rows-v2"
    assert [row.id for row in rows] == [q.id for q in [*cases, *controls]]
    asked, decisions = rows[: len(cases)], rows[len(cases) :]
    success = [row for row in asked if not row.issues]
    assert receipt["first"] == summarize(asked)
    assert receipt["successful"] == summarize(success)
    assert receipt["controls"] == summarize(decisions)
    assert receipt["warm"] == summarize(warm)
    assert receipt["by_domain"] == Counter(row.domain for row in success)
    for row, case in zip(asked, cases, strict=True):
        assert row.domain == case.domain
        if not row.issues:
            assert row.status == "complete" and row.answer_ids and row.evidence_hash
            assert row.hosts or row.source_hits
    for row, control in zip(decisions, controls, strict=True):
        assert not row.hosts and row.domain == "control"
        if not row.issues:
            assert row.status == control.status
    return rows, success, decisions, warm


def review_run(suite, receipt):
    rows, success, decisions, warm = verified_rows(suite, receipt)
    assert receipt["encoding"] == "o200k_base"
    assert len(success) >= 90 and sum(not r.issues for r in decisions) >= 38
    assert len(warm) == len(success)
    for first, repeat in zip(success, warm, strict=True):
        assert not repeat.hosts and not repeat.issues and repeat.status == "complete"
        assert first.id == repeat.id and first.evidence_hash == repeat.evidence_hash
        assert first.answer_ids == repeat.answer_ids
    assert not any(i.startswith("bad-citation:") for row in rows for i in row.issues)
    assert receipt["passed"] and not receipt["baseline"]
    return datetime.fromisoformat(receipt["completed_at"])


def test_additional_live_questions_and_rewordings(tmp_path):
    suite = SUITES / "field"
    review_run(suite, json.loads((DATA / "field.json").read_text()))
    rebuilt = tmp_path / "rephrased"
    rebuild("field", rebuilt)
    review_run(rebuilt, json.loads((DATA / "field-rephrased.json").read_text()))


@pytest.mark.parametrize("suite,name", [("cases", "identities"), ("field", "field-identities")])
def test_operator_precision_recall_and_abstention_keep_all_pairs(suite, name):
    _, _, pairs = load_suite(SUITES / suite)
    report = json.loads((DATA / f"{name}.json").read_text())
    assert len(pairs) == report["pairs"] == len(report["results"])
    selected = found = abstained = 0
    for pair, row in zip(pairs, report["results"], strict=True):
        assert row["id"] == pair.id and row["reason"]
        status = row["status"]
        assert status in ("match", "different", "unresolved")
        matched = status == "match"
        if matched:
            assert pair.same, pair.id
            selected += 1
            found += int(pair.same)
        abstained += int(status == "unresolved")
        assert row["category"] == (
            ("true_" if matched == pair.same else "false_")
            + ("positive" if matched else "negative")
        )
    assert report["counts"] == Counter(row["category"] for row in report["results"])
    assert report["precision"] == found / selected >= 0.98
    assert report["recall"] == found / sum(pair.same for pair in pairs)
    assert report["abstained"] == abstained


def test_every_new_operation_has_real_evidence():
    cases = TypeAdapter(list[Check]).validate_json((DATA / "new-operations.json").read_bytes())
    assert {(item.provider, item.capability) for item in cases} == OPERATIONS
    assert len(cases) == len({(c.provider, c.capability, str(c.options)) for c in cases})
    for case in cases:
        assert case.passed and not case.error and case.records and case.kind
        assert case.hosts and case.body_sha256 and case.fetched_at
        assert case.fetched_at.tzinfo is not None


def test_planning_comparison_uses_the_same_labels_and_reports_losses():
    questions = [
        entry
        for panel in ("field", "blind")
        for entry in json.loads((SUITES.parent / f"discovery_{panel}.json").read_bytes())
        if entry["expected"] != ["none"]
    ]
    ready_by_version = []
    for version in ("0.3", "0.4"):
        metric = json.loads((DATA.parent / version / "planning.json").read_bytes())
        assert metric["questions"] == len(questions) == 206
        assert metric["baseline"] is (version == "0.3")
        ready = set()
        for ordinal, (row, label) in enumerate(zip(metric["results"], questions, strict=True)):
            assert row["question"] == label["query"]
            expected = set(label["expected"])
            calls = set(row["calls"])
            assert row["hit"] == bool(expected.intersection(row["candidates"][:3]))
            assert row["ready"] == bool(calls & expected)
            assert row["wrong_only"] == bool(calls and calls.isdisjoint(expected))
            assert row["other_ready"] == sorted(calls - expected)
            if row["ready"]:
                ready.add(ordinal)
        for key in ("hit", "ready", "wrong_only", "other_ready"):
            assert metric[key] == sum(bool(item[key]) for item in metric["results"])
        ready_by_version.append(ready)
    before, after = ready_by_version
    assert (len(before), len(after), len(before - after)) == (36, 117, 5)
    # One package lookup occurs in both historical panels. Count it once here.
    assert len({row["query"] for row in questions}) == 205
    assert len({questions[index]["query"] for index in after}) == 116
    assert metric["wrong_only"] <= 2


def test_published_agent_trials_keep_empty_results_and_disclose_all_providers():
    installs = json.loads((DATA / "agent-installs.json").read_bytes())
    assert len({i["wheel_sha256"] for i in installs}) == len(installs) == 2
    tasks = [task for install in installs for task in install["questions"]]
    assert len(tasks) == 6 and len({t["question"] for t in tasks}) == 4
    assert sum(task["csv_rows_checked"] for task in tasks) == 8
    assert any(o["status"] == "empty" for task in tasks for o in task["observations"])
    for task in tasks:
        assert task["selected_ids"] and task["report_sha256"]
        if task["csv_rows_checked"]:
            assert task["csv_rows_checked"] == len(task["selected_ids"])
        for observation in task["observations"]:
            assert observation["provider"] in task["declared"]
            assert observation["status"] in {"ok", "empty"}
            assert (observation["records"] > 0) is (observation["status"] == "ok")
            assert observation["source_urls"] and observation["fetched_at"]
            assert observation["attribution"] and observation["license"]


def test_structured_input_receipts_keep_the_unconfigured_task():
    report = json.loads((DATA / "structured.json").read_bytes())
    totals = report["totals"]
    tasks = report["tasks"]
    assert totals["tasks"] == len(tasks) == 19
    assert totals["tool_calls"] == sum(t["tool_calls"] for t in tasks) == 30
    assert Counter(t["status"] for t in tasks) == {
        "passed": totals["passed"],
        "skipped": totals["skipped"],
    }
    assert totals["failed"] == 0
    assert [t["id"] for t in tasks if t["status"] == "skipped"] == ["sec-apple"]
    checks = [check for task in tasks for check in task["checks"]]
    assert len(checks) == 357 and all(check["ok"] for check in checks)


def test_live_refresh_reconciles_stable_and_moving_records():
    stable, moving = json.loads((DATA / "refresh.json").read_bytes())
    for experiment in (stable, moving):
        assert (
            query_digest(AskRequest.model_validate(experiment["recipe"]))
            == experiment["query_hash"]
        )
        initial, later = experiment["before"], experiment["refresh"]
        assert datetime.fromisoformat(initial["last_fetch"]) < datetime.fromisoformat(
            later["first_fetch"]
        )
        diff = Changes.model_validate(experiment["changes"])
        assert not diff.removed and not diff.added and not diff.unobserved
        assert experiment["exported_keys"] == diff.changed
        assert (initial["entries_sha256"] != later["entries_sha256"]) == bool(diff.changed)
        for window in (initial, later):
            assert window["http_200_cache_misses"] == (30 if experiment is stable else 1)
            assert window["rows"] == diff.unchanged + len(diff.changed)
    assert stable["changes"]["unchanged"] == 50 and not stable["exported_keys"]
    assert moving["exported_keys"] == ["25544"]


def test_three_independent_runs_match_frozen_cases_and_keep_audit_separate():
    suite = SUITES / "cases"
    times = []
    reference = hashlib.sha256((suite / "questions.json").read_bytes()).hexdigest()
    for n in (1, 2, 3):
        result = json.loads((DATA / f"run-{n}.json").read_bytes())
        times.append(review_run(suite, result))
        audit = json.loads((DATA / f"run-{n}.audit.json").read_bytes())
        assert audit["questions_sha256"] == reference
        assert {r["id"] for r in audit["cases"]} == {
            "places-04",
            "places-05",
            "banking-09",
            "economics-09",
        }
        assert len(audit["cases"]) == audit["confirmed"] + audit["diverged"] + audit["failed"] == 4
        assert audit["confirmed"] == sum(
            case["status"] in ("confirmed", "confirmed-with-revision") for case in audit["cases"]
        )
    assert times == sorted(set(times))


@pytest.mark.parametrize(
    "panel,filename,correct,decisions,blocked",
    [
        ("cases", "questions-rephrased.json", 78, 36, 0),
        ("confirmation", "confirmation.json", 74, 35, 2),
    ],
)
def test_publish_first_attempts_including_wrong_and_intercepted_requests(
    tmp_path, panel, filename, correct, decisions, blocked
):
    suite = tmp_path / panel
    rebuild(panel, suite)
    cases, controls, _ = load_suite(suite)
    report = json.loads((DATA / "first-attempts" / filename).read_text())
    assert report["suite_sha256"] == hashlib.sha256(
        (suite / "questions.json").read_bytes() + (suite / "controls.json").read_bytes()
    ).hexdigest()
    rows = TypeAdapter(list[Receipt]).validate_python(report["results"])
    assert [r.id for r in rows] == [q.id for q in [*cases, *controls]]
    first, checks = rows[: len(cases)], rows[len(cases) :]
    assert report["first"] == summarize(first)
    assert report["controls"] == summarize(checks)
    assert not report["passed"] and not report["baseline"]
    assert report["first"]["passed"] == correct
    assert report["controls"]["passed"] == decisions
    assert report["controls"]["publisher_attempts"] == blocked
    assert all("unsolicited-request" in row.issues for row in checks if row.hosts)


@pytest.mark.parametrize(
    "panel,filename",
    [("cases", "replay-wording.json"), ("confirmation", "replay-confirmation.json")],
)
def test_partial_replays_account_for_omissions_without_replacing_first_scores(
    tmp_path, panel, filename
):
    suite = tmp_path / panel
    rebuild(panel, suite)
    cases, controls, _ = load_suite(suite)
    report = json.loads((DATA / filename).read_text())
    assert report["suite_sha256"] == hashlib.sha256(
        (suite / "questions.json").read_bytes() + (suite / "controls.json").read_bytes()
    ).hexdigest()
    rows = TypeAdapter(list[Receipt]).validate_python(report["results"])
    warm = TypeAdapter(list[Receipt]).validate_python(report["warm_results"])
    omitted = {"economics-07", "economics-08"}
    attempted = [q for q in cases if q.id not in omitted]
    assert len(attempted) == 98 and len(controls) == 40
    assert [r.id for r in rows] == [q.id for q in [*attempted, *controls]]
    assert not report["passed"] and not report["baseline"]
    first, checks = rows[: len(attempted)], rows[len(attempted) :]
    assert report["first"] == summarize(first)
    assert report["controls"] == summarize(checks)
    assert report["warm"] == summarize(warm)
    assert not any(row.hosts for row in checks + warm)
    assert not any(row.issues for row in checks + warm)
    assert not report["first"]["bad_citations"]
    assert [row.status for row in checks] == [c.status for c in controls]
    successes = [r for r in first if not r.issues]
    assert report["successful"] == summarize(successes)
    assert [(r.id, r.evidence_hash) for r in warm] == [(r.id, r.evidence_hash) for r in successes]


@pytest.mark.parametrize(
    "earlier,follow_up,ids",
    [
        ("field", "single-objects", ["field-culture-02", "field-culture-08"]),
        ("field-rephrased", "single-book", ["field-culture-02"]),
        ("replay-wording", "single-byline", ["culture-09"]),
    ],
)
def test_each_live_catalog_follow_up_keeps_the_initial_miss(earlier, follow_up, ids):
    original = json.loads((DATA / f"{earlier}.json").read_text())
    report = json.loads((DATA / f"{follow_up}.json").read_text())
    assert report["suite_sha256"] == original["suite_sha256"]
    assert not report["passed"] and not report["baseline"]
    misses = {r["id"] for r in original["results"] if r["issues"]}
    assert set(ids) <= misses
    rows = TypeAdapter(list[Receipt]).validate_python(report["results"])
    warm = TypeAdapter(list[Receipt]).validate_python(report["warm_results"])
    assert [r.id for r in rows] == ids
    assert report["first"] == summarize(rows) and report["warm"] == summarize(warm)
    for row, replay in zip(rows, warm, strict=True):
        assert row.hosts and row.answer_ids and row.evidence_hash
        assert row.status == replay.status == "complete"
        assert row.id == replay.id and row.evidence_hash == replay.evidence_hash
        assert not row.issues and not replay.issues and not replay.hosts


def test_specialist_checks_have_fresh_and_cached_evidence():
    from additions import FILINGS, LIBRARY

    directory = DATA.parent / "0.5"
    live = TypeAdapter(list[Check]).validate_json((directory / "library.json").read_bytes())
    assert {(r.provider, r.capability) for r in live} == LIBRARY
    for row in live:
        assert row.passed and row.records and row.fetched_at and row.hosts and row.body_sha256
        assert row.elapsed_ms is not None and row.cached_ms is not None
    blocked = TypeAdapter(list[Check]).validate_json(
        (directory / "sec-unconfigured.json").read_bytes()
    )
    assert {(r.provider, r.capability) for r in blocked} == FILINGS
    assert all(not r.passed and r.error == "HTTP 503" and not r.hosts for r in blocked)


@pytest.mark.parametrize(
    ("panel", "filename"),
    [
        ("transfer", "first-wording"),
        ("transfer", "transfer-replay"),
        ("validation", "validation-first"),
        ("validation", "validation-replay"),
        ("validation", "verified-replay"),
        ("publication", "publication-first"),
        ("publication", "publication-replay"),
    ],
)
def test_wording_reports_keep_the_original_answer_keys_and_failures(tmp_path, panel, filename):
    suite = tmp_path / panel
    rebuild(panel, suite)
    report = json.loads((DATA.parent / "0.5" / f"{filename}.json").read_text())
    rows, correct, controls, warm = verified_rows(suite, report)
    assert not report["baseline"] and report["encoding"] is None
    assert len(rows) == 140 and len(controls) == 40
    assert [r.id for r in warm] == [r.id for r in correct]
    for first, again in zip(correct, warm, strict=True):
        if not again.issues:
            assert not again.hosts and again.status == "complete"
            assert again.evidence_hash == first.evidence_hash
            assert again.answer_ids == first.answer_ids
    assert report["passed"] == (
        len(correct) >= 90
        and sum(not r.issues for r in controls) >= 38
        and not any(r.issues for r in warm)
        and not any(i.startswith("bad-citation:") for r in rows for i in r.issues)
    )


def test_published_check_snapshot_requires_real_unique_results():
    from monitor import Report
    from pydantic import ValidationError

    raw = json.loads((ROOT / "docs/assets/checks.json").read_text())
    report = Report.model_validate(raw)
    assert len(report.checks) == 12 and all(r.passed for r in report.checks)
    raw["checks"][0]["records"] = 0
    with pytest.raises(ValidationError):
        Report.model_validate(raw)
    raw["checks"][0] = raw["checks"][1]
    with pytest.raises(ValidationError, match="duplicate"):
        Report.model_validate(raw)
