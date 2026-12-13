"""Prove the cross-engine comparison is strict, symmetric and cannot be satisfied by silence."""

import json
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

ACCEPTANCE = Path(__file__).parents[1] / "scripts" / "acceptance"
sys.path.insert(0, str(ACCEPTANCE))
import compare_runs as cr  # noqa: E402
from checks import Case, Check, load_suite  # noqa: E402

SUITE = ACCEPTANCE / "cases"
CASES, CONTROLS, _ = load_suite(SUITE)
HASH = cr.suite_sha256(SUITE)
AGENT = {"model": "agent-x", "instructions_sha256": "a" * 64}
BUDGET = {"max_turns": 12, "max_tool_calls": 20, "timeout_seconds": 120}


def operand(check: Check):
    if check.op in ("eq", "contains"):
        return check.value
    if check.op == "near":
        return check.value
    if check.op == "between":
        return check.value[0]
    return "present"


def entity_for(case: Case, index: int) -> dict:
    """Build the entity a correct engine would return from the case's own expected values."""
    expected = case.expect[index]
    item: dict = {"source_urls": [f"https://{expected.host}/record/{case.id}/{index}"]}
    for check in expected.checks:
        before = cr.resolve(item, check.path)
        value = operand(check)
        if check.op == "contains" and isinstance(before, str):
            value = f"{before} {value}"  # several substrings required of one field
        if check.path == "url" and not str(value).startswith("https://"):
            value = f"https://{expected.host}/{value}"
        cr.assign(item, check.path, value)
    return item


def attempt(q, outcome=None, entities=None, **metrics) -> dict:
    control = not isinstance(q, Case)
    if entities is None:
        entities = [] if control else [entity_for(q, i) for i in range(len(q.expect))]
    return {
        "id": q.id,
        "question_sha256": cr.question_sha256(q.question),
        "outcome": outcome or (q.status if control else "answered"),
        "error": None,
        "entities": entities,
        "latency_ms": metrics.get("latency_ms", 1500.0),
        "tokens": metrics.get("tokens", 4000),
        "cost_usd": metrics.get("cost_usd", 0.02),
    }


def run(engine="engine-a", **override) -> dict:
    body = {
        "engine": engine,
        "agent": AGENT,
        "budget": BUDGET,
        "suite_sha256": HASH,
        "metering": {"latency_ms": "measured", "tokens": "measured", "cost_usd": "measured"},
        "attempts": [attempt(q) for q in [*CASES, *CONTROLS]],
    }
    return body | override


def load(body: dict) -> cr.Run:
    return cr.Run.model_validate(body)


def swap(body: dict, case_id: str, **fields) -> dict:
    body["attempts"] = [a | fields if a["id"] == case_id else a for a in body["attempts"]]
    return body


def result(body: dict, case_id: str) -> list[str]:
    case = next(q for q in [*CASES, *CONTROLS] if q.id == case_id)
    return cr.score(
        case, next(cr.Attempt.model_validate(a) for a in body["attempts"] if a["id"] == case_id)
    )


def test_expected_values_pass_every_case_and_control():
    graded = [
        cr.score(q, a) for q, a in zip([*CASES, *CONTROLS], load(run()).attempts, strict=True)
    ]
    assert graded == [[]] * 140


def test_existing_check_operators_are_the_grader():
    case = next(q for q in CASES if q.id == "transport-06")
    body = run()
    for entities, expected in (
        (
            [{**entity_for(case, 0), "facts": {"latitude": 46.9, "longitude": 7.439129}}],
            ["wrong-answer:0"],  # outside tolerance
        ),
        ([{**entity_for(case, 0), "title": "Zurich HB"}], ["wrong-answer:0"]),
        ([{**entity_for(case, 0), "source_urls": ["https://example.org/x"]}], ["wrong-answer:0"]),
        (
            [{**entity_for(case, 0), "source_urls": ["http://transport.opendata.ch/x"]}],
            ["bad-citation:0", "wrong-answer:0"],
        ),
    ):
        assert result(swap(body, case.id, entities=entities), case.id) == expected


def test_answers_must_be_leads_not_a_bag_of_hits():
    case = next(q for q in CASES if q.id == "transport-06")
    right = entity_for(case, 0)
    wrong = {**right, "title": "Elsewhere"}
    body = swap(run(), case.id, entities=[wrong, right])
    assert result(body, case.id) == ["wrong-answer:0"]


def test_one_entity_cannot_satisfy_two_expectations():
    case = next(q for q in CASES if len(q.expect) > 1)
    first = entity_for(case, 0)
    body = swap(run(), case.id, entities=[first] * len(case.expect))
    assert result(body, case.id)


@pytest.mark.parametrize("outcome", ["timeout", "error", "budget_exhausted", "incomplete"])
def test_failures_are_scored_as_misses_and_retained(outcome):
    body = swap(run(), "transport-06", outcome=outcome, error="gave up", entities=[])
    assert result(body, "transport-06") == ["outcome:" + outcome]
    with pytest.raises(ValidationError, match="needs an error"):
        load(swap(run(), "transport-06", outcome=outcome, error=" "))


def test_controls_pass_only_by_the_expected_refusal_without_results():
    control = CONTROLS[0]
    assert result(swap(run(), control.id, outcome="answered"), control.id) == ["outcome:answered"]
    leaked = swap(run(), control.id, entities=[entity_for(CASES[0], 0)])
    assert result(leaked, control.id) == ["control-returned-results"]
    failed = swap(run(), control.id, outcome="timeout", error="slow")
    assert result(failed, control.id) == ["outcome:timeout"]


def test_report_aligns_by_case_and_keeps_failures():
    b = run("engine-b")
    swap(b, "transport-06", outcome="timeout", error="no answer in 120s", entities=[])
    swap(b, CONTROLS[0].id, outcome="answered")
    report = cr.compare(load(run()), load(b), SUITE)
    assert report["engines"]["engine-a"]["cases"] == {"total": 100, "passed": 100}
    assert report["engines"]["engine-b"]["cases"] == {"total": 100, "passed": 99}
    assert report["engines"]["engine-b"]["controls"] == {"total": 40, "passed": 39}
    assert report["engines"]["engine-b"]["outcomes"]["timeout"] == 1
    assert report["engines"]["engine-b"]["failures"]["transport-06"] == ["outcome:timeout"]
    assert report["agreement"] == {
        "both_passed": 138,
        "only_engine-a": 2,
        "only_engine-b": 0,
        "neither": 0,
    }
    row = next(r for r in report["rows"] if r["id"] == "transport-06")
    assert row["engine-b"]["error"] == "no answer in 120s"
    assert row["engine-a"]["source_urls"] == ["https://transport.opendata.ch/record/transport-06/0"]


def test_missing_extra_and_changed_questions_are_refused():
    missing = run("engine-b")
    missing["attempts"].pop()
    with pytest.raises(ValueError, match="strict coverage"):
        cr.compare(load(run()), load(missing), SUITE)
    extra = run("engine-b")
    extra["attempts"].append(attempt(CASES[0]) | {"id": "invented-01"})
    with pytest.raises(ValueError, match="strict coverage"):
        cr.compare(load(run()), load(extra), SUITE)
    other = swap(run("engine-b"), CASES[0].id, question_sha256="b" * 64)
    with pytest.raises(ValueError, match="not asked the suite question"):
        cr.compare(load(run()), load(other), SUITE)
    with pytest.raises(ValidationError, match="Repeated attempt"):
        load(run(attempts=run()["attempts"] * 2))


@pytest.mark.parametrize(
    "change",
    [
        {"agent": AGENT | {"model": "agent-y"}},
        {"agent": AGENT | {"instructions_sha256": "c" * 64}},
        {"budget": BUDGET | {"max_tool_calls": 40}},
        {"budget": BUDGET | {"timeout_seconds": 60}},
        {"suite_sha256": "d" * 64},
        {"engine": "engine-a"},
    ],
)
def test_unequal_agent_budget_or_inputs_are_refused(change):
    with pytest.raises(ValueError, match="differs|same engine|suite_sha256"):
        cr.compare(load(run()), load(run("engine-b") | change), SUITE)


def test_subset_scores_only_named_cases_and_still_requires_them():
    report = cr.compare(load(run()), load(run("engine-b")), SUITE, ["transport-06", "control-01"])
    assert report["subset"] and report["engines"]["engine-a"]["cases"]["total"] == 1
    partial = run("engine-b")
    partial["attempts"] = [a for a in partial["attempts"] if a["id"] != "control-01"]
    with pytest.raises(ValueError, match="missing"):
        cr.compare(load(run()), load(partial), SUITE, ["transport-06", "control-01"])


@pytest.mark.parametrize(
    ("metric", "state", "value", "message"),
    [
        ("tokens", "measured", None, "no value"),
        ("tokens", "measured", 0, "is free"),
        ("cost_usd", "measured", 0.0, "is free"),
        ("latency_ms", "measured", 0, "zero latency"),
        ("tokens", "unmeasured", 10, "declared unmeasured"),
        ("cost_usd", "declared_zero", 0.01, "declared zero"),
    ],
)
def test_cost_tokens_and_latency_cannot_be_missing_or_accidentally_free(
    metric, state, value, message
):
    body = run(metering=run()["metering"] | {metric: state})
    swap(body, "transport-06", **{metric: value})
    if state == "unmeasured":
        body["attempts"] = [
            a | {metric: 5} if a["id"] == "transport-06" else a for a in body["attempts"]
        ]
        body["attempts"] = [
            a if a["id"] == "transport-06" else a | {metric: None} for a in body["attempts"]
        ]
    if state == "declared_zero":
        body["attempts"] = [a | {metric: 0.0} for a in body["attempts"]]
        swap(body, "transport-06", **{metric: value})
    with pytest.raises(ValidationError, match=message):
        load(body)


def test_unmeasured_and_declared_zero_are_reported_not_hidden():
    unmetered = run(
        metering={"latency_ms": "measured", "tokens": "unmeasured", "cost_usd": "declared_zero"}
    )
    unmetered["attempts"] = [a | {"tokens": None, "cost_usd": 0.0} for a in unmetered["attempts"]]
    report = cr.compare(load(unmetered), load(run("engine-b")), SUITE)
    a = report["engines"]["engine-a"]
    assert a["metrics"]["tokens"] is None and a["metering"]["tokens"] == "unmeasured"
    assert a["metering"]["cost_usd"] == "declared_zero" and a["metrics"]["cost_usd"]["total"] == 0
    assert "unmeasured" in cr.table(report) and "declared_zero" in cr.table(report)
    assert report["engines"]["engine-b"]["metrics"]["latency_ms"]["total"] == 210000.0


def test_command_line_refuses_without_writing_a_score(tmp_path, capsys):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps(run()))
    b.write_text(json.dumps(run("engine-b", budget=BUDGET | {"max_turns": 3})))
    out = tmp_path / "report.json"
    assert cr.main(["compare", str(a), str(b), "--output", str(out)]) == 2
    assert "budget differs" in capsys.readouterr().err and not out.exists()
    b.write_text(json.dumps(run("engine-b")))
    assert cr.main(["compare", str(a), str(b), "--output", str(out)]) == 0
    assert json.loads(out.read_text())["engines"]["engine-b"]["cases"]["passed"] == 100


def test_export_maps_measured_pergamon_results_and_checks_parity(tmp_path):
    case = next(q for q in CASES if q.id == "transport-06")
    others = [q for q in [*CASES, *CONTROLS] if q is not case]
    raw, receipts = tmp_path / "raw", tmp_path / "run.json"
    raw.mkdir()

    def answer(c: Case) -> dict:
        sources, rows = [], []
        for i, e in enumerate(c.expect):
            item = entity_for(c, i)
            record = {"id": f"r{i}", "kind": "place", "title": item.get("title", "x"), "facts": {}}
            record |= {k: v for k, v in item.items() if k not in ("source_urls",)}
            record["facts"] = item.get("facts", {})
            record["title"] = item.get("title", "x")
            sources.append(
                {
                    "call": {"provider": "p", "capability": "c"},
                    "status": "ok",
                    "provenance": {
                        "source_urls": item["source_urls"],
                        "fetched_at": "2026-12-13T10:00:00Z",
                        "upstream_status": 200,
                    },
                    "records": [record],
                }
            )
            cells = {
                path: {
                    "value": record[path.split(".")[0]]
                    if "." not in path
                    else cr.resolve(record, path),
                    "source": i,
                    "record_id": f"r{i}",
                    "path": path,
                    "confidence": "direct",
                }
                for path in ["id"] + [ch.path for ch in e.checks]
            }
            rows.append({"key": f"r{i}", "fields": cells})
        return {"status": "complete", "sources": sources, "rows": rows}

    (raw / f"{case.id}.json").write_text(json.dumps(answer(case)))
    results = [
        {"id": case.id, "status": "complete", "elapsed_ms": 812.5, "issues": []},
    ]
    for q in others:
        results.append(
            {"id": q.id, "status": "error", "elapsed_ms": 30.0, "issues": ["ReadTimeout"]}
        )
    receipts.write_text(json.dumps({"suite_sha256": HASH, "results": results}))
    meta = tmp_path / "meta.json"
    meta.write_text(json.dumps({"agent": AGENT, "budget": BUDGET}))
    out = tmp_path / "pergamon.json"
    code = cr.main(
        [
            "export",
            "--receipts",
            str(receipts),
            "--raw",
            str(raw),
            "--meta",
            str(meta),
            "--output",
            str(out),
        ]
    )
    exported = cr.load_run(out)
    by_id = {a.id: a for a in exported.attempts}
    assert (
        exported.metering["tokens"] == "unmeasured"
        and exported.metering["latency_ms"] == "measured"
    )
    assert by_id[case.id].outcome == "answered" and by_id[case.id].latency_ms == 812.5
    assert not cr.score(case, by_id[case.id])
    assert by_id[CASES[0].id].outcome == "error" and "ReadTimeout" in (
        by_id[CASES[0].id].error or ""
    )
    assert code == 0
    # A receipt for the wrong suite is refused instead of silently relabelled.
    receipts.write_text(json.dumps({"suite_sha256": "e" * 64, "results": results}))
    assert (
        cr.main(
            [
                "export",
                "--receipts",
                str(receipts),
                "--raw",
                str(raw),
                "--meta",
                str(meta),
                "--output",
                str(out),
            ]
        )
        == 2
    )
