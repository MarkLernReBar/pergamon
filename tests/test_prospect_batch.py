"""Offline contract tests for the prospect batch runner.

``run_agent`` is mocked with representative pydantic-shaped replies, so no publisher,
network or DNS access happens: the Research service is built with a transport that
fails the test if anything tries to leave the machine.
"""

from __future__ import annotations

import csv
import io
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from pergamon.agent import AgentReply, AgentRequest
from pergamon.contracts import ErrorDetail
from pergamon.errors import InvalidOptions
from pergamon.local import AsyncLocal
from pergamon.prospect_batch import BatchReport, BatchRow, batch
from pergamon.questions import Coverage
from pergamon.research import RecordCall, Research, SourceResult
from pergamon.sessions import SessionStore
from pergamon.workflow_models import WorkflowReport, parse_workflow_request


def _refuse(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"No publisher access in batch tests: {request.url}")


@pytest.fixture
async def service(settings) -> Research:
    # run_agent is mocked below; the service is only passed through.
    async with AsyncLocal(
        settings=settings, transport=httpx.MockTransport(_refuse), resolve_dns=False
    ) as local:
        yield local._service


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


class MockAgent:
    """Scripted run_agent stand-in: one reply queue per row (per store), calls recorded."""

    def __init__(self) -> None:
        self.calls: list[tuple[AgentRequest, SessionStore]] = []
        self.scripts: dict[str, list[AgentReply]] = {}
        self.failures: dict[str, Exception] = {}
        self._queues: dict[int, list[AgentReply]] = {}

    def script(self, name: str, *replies: AgentReply) -> None:
        self.scripts[name] = list(replies)

    async def __call__(
        self, service: Research, store: SessionStore, request: AgentRequest
    ) -> AgentReply:
        self.calls.append((request, store))
        key = id(store)
        if request.topic == "agent":
            name = request.inputs.get("query")
            assert isinstance(name, str)
            if name in self.failures:
                raise self.failures[name]
            self._queues[key] = list(self.scripts.get(name, []))
        queue = self._queues.get(key, [])
        if not queue:
            raise AssertionError(
                f"No scripted run_agent reply for topic={request.topic} inputs={request.inputs}"
            )
        return queue.pop(0)


def _run_reply() -> AgentReply:
    return AgentReply(
        status="complete",
        guidance="Matched directory prospects for this company.",
        export=AgentRequest(topic="session", query="a" * 32, inputs={"part": "csv"}),
    )


_FLAT_CSV = (
    "row_key,title,url,citations,status,scope,limitations\n"
    'r1,"Blue Line Towing",https://bbb.example/blue-line,"[{""provider"":""bbb""}]",complete,US,\n'
    "r2,Blue Line Towing II,https://yp.example/blue-line,[],partial,US,\n"
)


async def test_preview_keeps_every_input_without_publisher_calls(
    service: Research, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = MockAgent()
    mock.script(
        "Blue Line Towing",
        AgentReply(
            status="preview",
            guidance="No publisher contacted. Check the scope and pass run to research.",
        ),
    )
    monkeypatch.setattr("pergamon.prospect_batch.run_agent", mock)
    path = _write(
        tmp_path / "list.csv",
        "id,name,location,website,phone,notes\n"
        ' a-1 ,Blue Line Towing,"Austin, TX", https://blueline.example , 512-555-0100 , x\n'
        '   ,Blue Line Towing,"Austin, TX",, ,\n'
        " , No Location Towing ,  ,,,\n",
    )

    report = await batch(service, path, run=False)

    assert isinstance(report, BatchReport)
    assert report.status == "preview" and report.run is False
    assert [row.row for row in report.rows] == [2, 3, 4]
    assert [row.name for row in report.rows] == [
        "Blue Line Towing",
        "Blue Line Towing",
        "No Location Towing",
    ]
    assert report.rows[0].id == "a-1"
    assert report.rows[0].location == "Austin, TX"
    assert report.rows[0].website == "https://blueline.example"
    assert report.rows[0].phone == "512-555-0100"
    assert report.rows[1].id is None and report.rows[1].website is None
    invalid = report.rows[2]
    assert invalid.status == "failed" and invalid.location is None
    assert any("location" in error.lower() for error in invalid.errors)
    assert all(row.candidate_count == 0 and row.candidates == [] for row in report.rows)

    assert [request.inputs for request, _ in mock.calls] == [
        {
            "query": "Blue Line Towing",
            "location": "Austin, TX",
            "mode": "company",
            "website": "https://blueline.example",
            "phone": "512-555-0100",
        },
        {"query": "Blue Line Towing", "location": "Austin, TX", "mode": "company"},
    ]
    assert all(request.preview is True for request, _ in mock.calls)
    assert all(request.limit == 3 for request, _ in mock.calls)
    assert [request.query for request, _ in mock.calls] == [
        "workflow prospect",
        "workflow prospect",
    ]
    stores = [store for _, store in mock.calls]
    assert len(stores) == 2 and stores[0] is not stores[1]
    assert all(store.directory is None for store in stores)

    text = report.csv()
    assert text.splitlines()[0] == (
        "input_row,input_id,input_name,input_location,input_website,input_phone,input_status,input_errors"
    )
    rows = list(csv.reader(io.StringIO(text)))
    assert [row[:3] for row in rows[1:]] == [
        ["2", "a-1", "Blue Line Towing"],
        ["3", "", "Blue Line Towing"],
        ["4", "", "No Location Towing"],
    ]


async def test_live_run_exports_cited_candidates_with_prefixed_columns(
    service: Research, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = MockAgent()
    mock.script(
        "Blue Line Towing",
        _run_reply(),
        AgentReply(
            status="complete", guidance="Cited flat CSV from the saved session.", csv=_FLAT_CSV
        ),
    )
    monkeypatch.setattr("pergamon.prospect_batch.run_agent", mock)
    path = _write(
        tmp_path / "list.csv",
        'name,location\n"Blue Line Towing","Austin, TX"\nNo Location Towing,,\n',
    )

    report = await batch(service, path, run=True, limit=5)

    assert report.status == "partial"
    assert [row.status for row in report.rows] == ["complete", "failed"]
    assert any("location" in error.lower() for error in report.rows[1].errors)

    run_call, export_call = mock.calls
    assert run_call[0].preview is False and run_call[0].limit == 5
    assert run_call[1] is export_call[1]
    assert export_call[0].topic == "session" and export_call[0].inputs == {"part": "csv"}
    assert export_call[0].preview is False

    row = report.rows[0]
    assert row.candidate_count == 2
    assert row.candidates[0] == {
        "row_key": "r1",
        "title": "Blue Line Towing",
        "url": "https://bbb.example/blue-line",
        "citations": '[{"provider":"bbb"}]',
        "status": "complete",
        "scope": "US",
        "limitations": "",
    }
    assert row.candidates[1]["row_key"] == "r2"

    rows = list(csv.reader(io.StringIO(report.csv())))
    header, first = rows[0], rows[1]
    assert header[:6] == [
        "input_row",
        "input_id",
        "input_name",
        "input_location",
        "input_website",
        "input_phone",
    ]
    assert header[6:8] == ["input_status", "input_errors"]
    assert header[8:] == [
        "prospect_citations",
        "prospect_limitations",
        "prospect_row_key",
        "prospect_scope",
        "prospect_status",
        "prospect_title",
        "prospect_url",
    ]
    exported = dict(zip(header, first, strict=False))
    assert exported["input_row"] == "2"
    assert exported["input_name"] == "Blue Line Towing"
    assert exported["prospect_title"] == "Blue Line Towing"
    assert exported["prospect_row_key"] == "r1"
    assert exported["prospect_status"] == "complete"
    # The failed row keeps its input line with empty cited cells, after both candidates.
    second = rows[3]
    assert second[:6] == ["3", "", "No Location Towing", "", "", ""]
    assert second[6] == "failed" and "location" in second[7]
    assert second[8:] == [""] * 7


def test_report_csv_cells_are_spreadsheet_safe() -> None:
    report = BatchReport(
        status="preview",
        run=False,
        rows=[
            BatchRow(
                row=2,
                id="=cmd",
                name="-Add Towing",
                location="Austin, TX",
                status="preview",
            )
        ],
    )
    assert report.csv() == (
        "input_row,input_id,input_name,input_location,input_website,input_phone,input_status,input_errors\r\n"
        "2,'=cmd,'-Add Towing,\"Austin, TX\",,,preview,\r\n"
    )


async def test_live_run_preserves_source_failure_reasons(
    service: Research, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failure = WorkflowReport(
        status="failed",
        guidance="Every directory source refused the company query.",
        recipe=parse_workflow_request(
            {"workflow": "hiring", "inputs": {"provider": "greenhouse", "board": "engineering"}}
        ),
        rows=[],
        coverage=Coverage(scope="company"),
        sources=[
            SourceResult(
                call=RecordCall(provider="allbiz", capability="search.companies", options={}),
                status="error",
                error=ErrorDetail(code="upstream_refused", message="403 blocked"),
            )
        ],
    )
    mock = MockAgent()
    mock.script(
        "Blue Line Towing",
        AgentReply(
            status="failed",
            guidance="Every directory source refused the company query.",
            failure=failure,
        ),
    )
    monkeypatch.setattr("pergamon.prospect_batch.run_agent", mock)
    path = _write(tmp_path / "list.csv", 'name,location\n"Blue Line Towing","Austin, TX"\n')

    report = await batch(service, path, run=True)

    assert report.status == "failed"
    row = report.rows[0]
    assert row.status == "failed" and row.candidate_count == 0
    assert row.errors == [
        "Every directory source refused the company query.",
        "allbiz/search.companies: upstream_refused: 403 blocked",
    ]
    # The failed row is still kept on the CSV surface with its inputs.
    lines = list(csv.reader(io.StringIO(report.csv())))
    assert lines[1][:3] == ["2", "", "Blue Line Towing"]


async def test_one_broken_row_never_stops_the_batch(
    service: Research, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = MockAgent()
    mock.script(
        "Blue Line Towing",
        _run_reply(),
        AgentReply(
            status="complete",
            guidance="Cited flat CSV.",
            csv="row_key,title\nr1,Blue Line Towing\n",
        ),
    )
    mock.failures["Broken Towing"] = RuntimeError("gateway closed")
    monkeypatch.setattr("pergamon.prospect_batch.run_agent", mock)
    path = _write(
        tmp_path / "list.csv",
        'name,location\n"Broken Towing","Austin, TX"\n"Blue Line Towing","Austin, TX"\n',
    )

    report = await batch(service, path, run=True)

    assert report.status == "partial"
    assert [row.status for row in report.rows] == ["failed", "complete"]
    assert report.rows[0].errors == ["RuntimeError: gateway closed"]
    assert report.rows[1].candidate_count == 1


async def test_export_leg_failures_are_row_failures(
    service: Research, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = MockAgent()
    mock.script(
        "Blue Line Towing",
        _run_reply(),
        AgentReply(status="complete", guidance="No data."),
    )
    monkeypatch.setattr("pergamon.prospect_batch.run_agent", mock)
    path = _write(tmp_path / "list.csv", 'name,location\n"Blue Line Towing","Austin, TX"\n')

    report = await batch(service, path, run=True)

    assert report.status == "failed"
    row = report.rows[0]
    assert row.status == "failed"
    assert row.errors == ["The cited CSV export returned no data."]


async def test_empty_list_and_bad_limit_are_never_success(
    service: Research, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = MockAgent()
    monkeypatch.setattr("pergamon.prospect_batch.run_agent", mock)
    header_only = _write(tmp_path / "list.csv", "name,location\n")
    empty = _write(tmp_path / "empty.csv", "")

    for path in (header_only, empty):
        report = await batch(service, path, run=True)
        assert report.status == "empty" and report.rows == []
        with pytest.raises(InvalidOptions):
            report.csv()
    assert mock.calls == []

    with pytest.raises(InvalidOptions):
        await batch(service, header_only, limit=0)
    with pytest.raises(InvalidOptions):
        await batch(service, header_only, limit=21)


async def test_unreadable_list_is_a_typed_refusal(
    service: Research, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = MockAgent()
    monkeypatch.setattr("pergamon.prospect_batch.run_agent", mock)
    with pytest.raises(InvalidOptions):
        await batch(service, tmp_path / "missing.csv", run=True)
    with pytest.raises(InvalidOptions):
        await batch(service, tmp_path, run=True)
    assert mock.calls == []


def test_batch_report_rejects_unknown_fields_and_bad_status() -> None:
    with pytest.raises(ValidationError):
        BatchReport.model_validate({"status": "success", "run": False, "rows": []})
    with pytest.raises(ValidationError):
        BatchReport.model_validate({"status": "empty", "run": False, "rows": [], "extra": True})
