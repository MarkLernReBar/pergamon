"""Offline watch coverage: baselines, exact cited diffs, preservation and invalid state."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import pergamon.watch as watch
from pergamon.contracts import ErrorDetail, SourceProvenance
from pergamon.errors import InvalidOptions
from pergamon.questions import Coverage
from pergamon.research import Record, RecordCall, Research, SourceResult
from pergamon.tables import finish_table, record_row
from pergamon.watch import WatchResult, WatchState, compare_reports, watch_once
from pergamon.workflow_models import WorkflowReport, WorkflowRequest, parse_workflow_request

RECIPE = parse_workflow_request({"workflow": "paper", "inputs": {"doi": "10.1000/test"}})
OTHER = parse_workflow_request({"workflow": "paper", "inputs": {"doi": "10.1000/other"}})
CALL = RecordCall(provider="crossref", capability="works.list", options={})
FETCHED = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
PROVENANCE = SourceProvenance(
    source_urls=["https://example.org/list"], fetched_at=FETCHED, upstream_status=200
)


def record(identifier: str, title: str) -> Record:
    return Record(
        id=identifier,
        kind="publication",
        title=title,
        url=f"https://example.org/{identifier}",
        facts={},
    )


def full_report(
    records: list[Record], *, recipe: WorkflowRequest = RECIPE, exhaustive: bool = True
) -> WorkflowReport:
    built = WorkflowReport(
        recipe=recipe,
        status="complete",
        guidance="Watch fixture.",
        coverage=Coverage(scope="test", exhaustive=exhaustive),
        sources=[SourceResult(call=CALL, status="ok", provenance=PROVENANCE, records=records)],
        rows=[record_row(0, item) for item in records],
    )
    return finish_table(built, recipe.query_hash(), None)


def failed_report() -> WorkflowReport:
    built = WorkflowReport(
        recipe=RECIPE,
        status="failed",
        guidance="The publisher was unreachable.",
        coverage=Coverage(scope="test"),
        sources=[
            SourceResult(
                call=CALL,
                status="error",
                error=ErrorDetail(code="upstream_error", message="Service unavailable"),
            )
        ],
        rows=[],
    )
    return finish_table(built, RECIPE.query_hash(), None)


class Runs:
    """Scripted run_workflow replacement that records each request it receives."""

    def __init__(self) -> None:
        self.reports: list[WorkflowReport] = []
        self.requests: list[WorkflowRequest] = []

    def push(self, *reports: WorkflowReport) -> None:
        self.reports.extend(reports)


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> Runs:
    planned = Runs()

    async def fake(
        service: Research, request: WorkflowRequest, request_id: str
    ) -> WorkflowReport:
        assert request_id == "watch"
        planned.requests.append(request)
        return planned.reports.pop(0)

    monkeypatch.setattr(watch, "run_workflow", fake)
    return planned


async def run_once(runs: Runs, path: Path) -> WatchResult:
    # The scripted run never touches the service, so no real one is built here.
    return await watch_once(None, RECIPE, path)  # type: ignore[arg-type]


async def test_first_run_stores_a_private_baseline_and_a_repeat_matches_it(runs, tmp_path):
    runs.push(
        full_report([record("a", "Steady title")]),
        full_report([record("a", "Steady title")]),
    )
    state = tmp_path / "watch" / "paper.json"
    first = await run_once(runs, state)
    assert first.baseline and first.status == "complete" and not first.failures
    assert first.changes is None and first.rows == []
    stored = WatchState.model_validate_json(state.read_text(encoding="utf-8"))
    assert stored.query_hash == RECIPE.query_hash()
    assert stored.report.rows[0].key == "a"
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    assert runs.requests[0].fresh and not runs.requests[0].preview
    second = await run_once(runs, state)
    assert not second.baseline and not second.preserved
    assert second.changes is not None and second.changes.unchanged == 1
    assert not second.changes.added and not second.changes.changed and second.rows == []


async def test_changed_fields_report_exact_old_and_new_cited_values(runs, tmp_path):
    runs.push(
        full_report([record("a", "First title")]),
        full_report([record("a", "Second title")]),
    )
    state = tmp_path / "paper.json"
    await run_once(runs, state)
    result = await run_once(runs, state)
    assert result.changes is not None and result.changes.changed == ["a"]
    assert [(row.key, row.change) for row in result.rows] == [("a", "changed")]
    diff = result.rows[0]
    assert diff.reason == ["title"]
    sides = [(field.field, field.old is not None, field.new is not None) for field in diff.fields]
    assert sides == [("title", True, True)]
    change = diff.fields[0]
    assert change.old is not None and change.new is not None
    assert change.old.value == "First title" and change.new.value == "Second title"
    for side in (change.old, change.new):
        assert side.provider == "crossref" and side.capability == "works.list"
        assert side.record_id == "a" and side.path == "title" and side.confidence == "direct"
        assert side.source_urls == ["https://example.org/list"] and side.fetched_at == FETCHED
    stored = WatchState.model_validate_json(state.read_text(encoding="utf-8"))
    assert stored.report.rows[0].fields["title"].value == "Second title"


async def test_added_and_removed_rows_report_their_cited_fields(runs, tmp_path):
    runs.push(
        full_report([record("a", "Gone"), record("b", "Stays")]),
        full_report([record("b", "Stays"), record("c", "Arrives")]),
    )
    state = tmp_path / "paper.json"
    await run_once(runs, state)
    result = await run_once(runs, state)
    assert result.changes is not None
    assert result.changes.added == ["c"] and result.changes.removed == ["a"]
    assert [(row.key, row.change) for row in result.rows] == [("c", "added"), ("a", "removed")]
    added, removed = result.rows
    assert added.reason and added.reason == sorted(added.reason)
    assert all(field.old is None and field.new is not None for field in added.fields)
    assert "title" in removed.reason
    assert all(field.old is not None and field.new is None for field in removed.fields)
    title = next(field for field in removed.fields if field.field == "title")
    assert title.old is not None and title.old.value == "Gone"


async def test_a_bounded_window_reports_unobserved_rows_without_removing_them(runs, tmp_path):
    runs.push(
        full_report([record("a", "One"), record("b", "Two")], exhaustive=True),
        full_report([record("a", "One")], exhaustive=False),
    )
    state = tmp_path / "paper.json"
    await run_once(runs, state)
    result = await run_once(runs, state)
    assert result.changes is not None
    assert result.changes.unobserved == ["b"] and result.changes.removed == []
    assert result.rows == []


async def test_a_failed_run_preserves_the_baseline_for_the_next_comparison(runs, tmp_path):
    runs.push(
        full_report([record("a", "One")]),
        failed_report(),
        full_report([record("a", "One"), record("b", "Two")]),
    )
    state = tmp_path / "paper.json"
    await run_once(runs, state)
    before = state.read_bytes()
    failed = await run_once(runs, state)
    assert failed.preserved and failed.status == "failed" and failed.changes is None
    assert [failure.provider for failure in failed.failures] == ["crossref"]
    assert "Service unavailable" in failed.failures[0].error
    assert state.read_bytes() == before
    after = await run_once(runs, state)
    assert after.changes is not None and after.changes.added == ["b"]


async def test_a_failed_first_run_stores_nothing(runs, tmp_path):
    runs.push(failed_report())
    state = tmp_path / "paper.json"
    result = await run_once(runs, state)
    assert not result.baseline and not result.preserved and result.status == "failed"
    assert result.failures and result.failures[0].error == "upstream_error: Service unavailable"
    assert not state.exists()


async def test_invalid_state_is_refused_and_never_replaced(runs, tmp_path):
    state = tmp_path / "paper.json"
    state.write_text("{not json", encoding="utf-8")
    runs.push(full_report([record("a", "One")]))
    with pytest.raises(InvalidOptions, match="Invalid watch state"):
        await run_once(runs, state)
    assert state.read_text(encoding="utf-8") == "{not json"
    other = WatchState(query_hash=OTHER.query_hash(), report=full_report([record("a", "One")]))
    state.write_text(other.model_dump_json(), encoding="utf-8")
    with pytest.raises(InvalidOptions, match="different recipe"):
        await run_once(runs, state)
    empty = WatchState(query_hash=RECIPE.query_hash(), report=failed_report())
    state.write_text(empty.model_dump_json(), encoding="utf-8")
    with pytest.raises(InvalidOptions, match="no snapshot"):
        await run_once(runs, state)


async def test_compare_reports_needs_the_same_recipe_and_snapshots():
    one = full_report([record("a", "One")])
    with pytest.raises(InvalidOptions, match="same recipe"):
        compare_reports(one, full_report([record("a", "One")], recipe=OTHER))
    bare = one.model_copy(update={"snapshot": None})
    with pytest.raises(InvalidOptions, match="carry a snapshot"):
        compare_reports(bare, one)


async def test_partial_failure_does_not_make_a_recovered_record_look_new(runs, tmp_path):
    full = full_report([record("a", "One"), record("b", "Two")])
    partial = full_report([record("a", "One")], exhaustive=False)
    partial.status = "partial"
    partial.sources.extend(failed_report().sources)
    runs.push(full, partial, full)
    path = tmp_path / "state.json"
    await run_once(runs, path)
    result = await run_once(runs, path)
    assert result.preserved and result.failures and result.changes.unobserved == ["b"]
    after = await run_once(runs, path)
    assert after.changes.unchanged == 2 and not after.changes.added


def with_gap(report: WorkflowReport, *, minutes: int = 5) -> WorkflowReport:
    """The same report, from a source that lost some of its requests."""
    [source] = report.sources
    source.provenance = PROVENANCE.model_copy(
        update={"failed_reads": 1, "fetched_at": FETCHED + timedelta(minutes=minutes)}
    )
    report.status = "partial"
    return report


async def test_a_partial_read_adds_rows_and_keeps_the_last_whole_read(runs, tmp_path):
    one, two = record("a", "One"), record("b", "Two")
    runs.push(full_report([one]), with_gap(full_report([one, two])), failed_report())
    runs.push(full_report([one, two]))
    path = tmp_path / "state.json"
    await run_once(runs, path)
    part = await run_once(runs, path)
    assert part.changes.added == ["b"] and not part.preserved
    # An earlier version takes the same file. It refuses only a new field of the state itself.
    held = json.loads(path.read_text(encoding="utf-8"))
    assert held.keys() == {"version", "query_hash", "report"}
    assert held["report"].keys() <= WorkflowReport.model_fields.keys()
    down = await run_once(runs, path)
    assert down.baseline_partial and down.confirmed_at == FETCHED, "Only the first read was whole"
    assert not (await run_once(runs, path)).changes.added


async def test_a_source_that_did_not_answer_stores_nothing(runs, tmp_path):
    """The rows of the other sources can be matched with it, so they do not count as new."""
    one, two = record("a", "One"), record("b", "Two")
    half = full_report([one, two])
    half.status = "partial"
    half.sources.extend(failed_report().sources)
    runs.push(full_report([one]), half)
    path = tmp_path / "state.json"
    await run_once(runs, path)
    kept = path.read_bytes()
    result = await run_once(runs, path)
    assert result.preserved and path.read_bytes() == kept


async def test_x7_a_slow_run_does_not_undo_what_another_run_stored(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Two runs share a state file. A run never replaces a state that it did not compare with."""
    path = tmp_path / "watch.json"
    meanwhile: list[str] = []
    seen = [record("one", "Old title")]

    async def run(service: Research, request: WorkflowRequest, request_id: str) -> WorkflowReport:
        report = full_report(list(seen))
        if meanwhile:  # The other run begins and ends while this one still reads.
            seen[0] = record("one", meanwhile.pop())
            other = await watch_once(None, RECIPE, path)  # type: ignore[arg-type]
            assert not other.preserved
        return report

    monkeypatch.setattr(watch, "run_workflow", run)

    async def look() -> WatchResult:
        return await watch_once(None, RECIPE, path)  # type: ignore[arg-type]

    # Without a baseline, the later end of the older run is no baseline either.
    meanwhile.append("New title")
    first = await look()
    assert first.preserved and not first.baseline and first.confirmed_at == FETCHED
    assert not (await look()).rows, "The newer title is stored"

    seen[0] = record("one", "Old title")
    meanwhile.append("Newest title")
    late = await look()
    assert late.preserved and [row.change for row in late.rows] == ["changed"]
    after = await look()
    assert not after.rows and not after.preserved
    # A deleted file is a request for a new baseline, also during a run.
    path.unlink()
    assert (await look()).baseline
