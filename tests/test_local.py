"""Exercise the in-process library interface against the shared production services."""

from __future__ import annotations

import csv
import io
import json

import httpx
import pytest

from pergamon.client import AskUnavailable
from pergamon.config import Settings
from pergamon.errors import InvalidOptions
from pergamon.local import AsyncLocal, Local
from pergamon.research import RecordCall

EIN_Q = "Which charity holds EIN 13-1684331?"
EIN_PAYLOAD = {
    "organization": {
        "ein": 131684331,
        "name": "Ford Foundation",
        "city": "New York",
        "state": "NY",
    }
}
HIRING = {"workflow": "hiring", "inputs": {"provider": "greenhouse", "board": "sample"}}
GREENHOUSE_HOST = "boards-api.greenhouse.io"


def offline(request: httpx.Request) -> httpx.Response:
    pytest.fail(f"Unexpected publisher request to {request.url.host}")


def enabled(settings: Settings) -> Settings:
    return settings.model_copy(update={"enable_ask": True})


def _board_page(pairs: list[tuple[int, str]]) -> httpx.Response:
    """One Greenhouse board page, shaped like the real boards-api response."""
    return httpx.Response(
        200,
        json={
            "jobs": [
                {
                    "id": job_id,
                    "title": title,
                    "absolute_url": f"https://boards.greenhouse.io/sample/jobs/{job_id}",
                    "updated_at": "2026-12-15T10:00:00-05:00",
                    "first_published": "2026-12-01T10:00:00-05:00",
                    "location": {"name": "New York, NY, USA"},
                }
                for job_id, title in pairs
            ]
        },
    )


class Board:
    """Replay staged Greenhouse board pages and record every request path."""

    def __init__(self, pages: list[list[tuple[int, str]]]) -> None:
        self._pages = iter(pages)
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == GREENHOUSE_HOST, request.url
        self.paths.append(request.url.path)
        return _board_page(next(self._pages))


class Organization:
    """Mock the ProPublica organization endpoint the EIN question reads, counting reads."""

    def __init__(self, name: str = "Ford Foundation") -> None:
        self.name = name
        self.reads = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("131684331.json"), request.url
        self.reads += 1
        body = json.loads(json.dumps(EIN_PAYLOAD))
        body["organization"]["name"] = self.name
        return httpx.Response(200, json=body)


def test_local_plan_and_workflow_preview_stay_offline(settings):
    with Local(settings=settings, transport=httpx.MockTransport(offline)) as local:
        plan = local.plan("workflow hiring", inputs=HIRING["inputs"])
        assert plan.route == "workflow" and plan.workflow is not None
        assert plan.workflow.research is not None
        report = local.run_workflow({**HIRING, "preview": True})
        assert report.status == "preview" and report.guidance
        assert not report.sources and not report.rows and not report.snapshot
        assert report.coverage.possible_providers == ["greenhouse"]


def test_local_question_preview_stays_offline(settings):
    with Local(settings=enabled(settings), transport=httpx.MockTransport(offline)) as local:
        report = local.preview(EIN_Q)
    assert report.status == "preview"
    assert [call.options for call in report.calls] == [{"ein": "131684331"}]
    assert report.sources == [] and report.rows == []


def test_local_ask_requires_enablement(settings):
    disabled = settings.model_copy(update={"enable_ask": False})
    with Local(settings=disabled, transport=httpx.MockTransport(offline)) as local:
        with pytest.raises(AskUnavailable, match="disabled"):
            local.ask(EIN_Q)
        with pytest.raises(AskUnavailable):
            local.preview(EIN_Q)
    with Local(settings=settings, transport=httpx.MockTransport(offline)) as local:
        assert local.preview(EIN_Q).status == "preview"


def test_local_ask_rejects_invalid_options_before_any_request(settings):
    with Local(settings=enabled(settings), transport=httpx.MockTransport(offline)) as local:
        with pytest.raises(InvalidOptions, match="1-300"):
            local.ask("x" * 400)
        with pytest.raises(InvalidOptions, match="1-60"):
            local.ask(EIN_Q, max_calls=0)


def test_local_ask_returns_cited_rows(settings):
    upstream = Organization()
    with Local(settings=enabled(settings), transport=httpx.MockTransport(upstream)) as local:
        report = local.ask(EIN_Q)
        assert report.status == "complete"
        (row,) = report.rows
        title = row.fields["title"]
        assert title.value == "Ford Foundation" and title.path == "title"
        source = report.sources[title.source]
        assert source.provenance is not None
        assert source.provenance.source_urls[0].endswith("131684331.json")
        assert upstream.reads == 1
        text = local.csv(report)
    assert upstream.reads == 1  # CSV rendering is local and never re-reads the question
    (exported,) = csv.DictReader(io.StringIO(text))
    assert exported["title"] == "Ford Foundation" and exported["row_key"] == row.key


def test_local_refresh_rereads_and_reports_changes(settings):
    upstream = Organization()
    with Local(settings=enabled(settings), transport=httpx.MockTransport(upstream)) as local:
        original = local.ask(EIN_Q)
        upstream.name = "Renamed Foundation"
        refreshed = local.refresh(original)
    assert upstream.reads == 2
    assert refreshed.status == "complete" and refreshed.changes is not None
    assert refreshed.changes.changed == [original.rows[0].key]
    assert refreshed.changes.removed == [] and refreshed.changes.unchanged == 0
    assert refreshed.rows[0].fields["title"].value == "Renamed Foundation"


async def test_async_local_ask_returns_cited_rows(settings):
    upstream = Organization()
    async with AsyncLocal(
        settings=enabled(settings), transport=httpx.MockTransport(upstream)
    ) as local:
        report = await local.ask(EIN_Q)
        assert report.status == "complete"
        (row,) = report.rows
        assert row.fields["title"].value == "Ford Foundation"
        assert upstream.reads == 1
        text = local.csv(report)
    (exported,) = csv.DictReader(io.StringIO(text))
    assert exported["title"] == "Ford Foundation"


def test_local_hiring_workflow_runs_and_refreshes_through_the_provider(settings):
    board = Board(
        [
            [(1, "Engineer"), (2, "Engineer II"), (5, "Lawyer")],
            [(1, "Principal engineer"), (3, "Engineer III")],
            [(4, "Engineer IV"), (6, "Engineer VI"), (7, "Engineer VII")],
        ]
    )
    request = {**HIRING, "inputs": {**HIRING["inputs"], "title": "Engineer"}, "limit": 2}
    with Local(settings=settings, transport=httpx.MockTransport(board)) as local:
        report = local.run_workflow(request)
        assert report.status == "complete" and len(report.rows) == 2
        assert report.coverage.exhaustive and report.coverage.total == 2
        title = report.rows[0].fields["title"]
        assert title.path == "title" and title.source == 0
        source = report.sources[0]
        assert source.provenance is not None
        assert source.provenance.source_urls == [
            f"https://{GREENHOUSE_HOST}/v1/boards/sample/jobs?content=false"
        ]
        text = local.workflow_csv(report)
        exported = list(csv.DictReader(io.StringIO(text)))
        assert len(exported) == 2
        citation = json.loads(exported[0]["field_sources"])["title"]
        assert citation["provider"] == "greenhouse" and citation["path"] == "title"
        assert citation["source_urls"] == source.provenance.source_urls
        reads = len(board.paths)
        follow_up = local.refresh_workflow(report)
        assert follow_up.status == "complete"
        assert follow_up.changes.model_dump() == {
            "added": ["greenhouse:3"],
            "changed": ["greenhouse:1"],
            "removed": ["greenhouse:2"],
            "unobserved": [],
            "unchanged": 0,
        }
        assert len(board.paths) == reads + 1
    assert len(board.paths) == 2 and all(path.endswith("/jobs") for path in board.paths)


async def test_async_local_hiring_workflow_runs_and_refreshes_through_the_provider(settings):
    board = Board(
        [
            [(1, "Engineer"), (2, "Engineer II"), (5, "Lawyer")],
            [(1, "Principal engineer"), (3, "Engineer III")],
        ]
    )
    request = {**HIRING, "inputs": {**HIRING["inputs"], "title": "Engineer"}, "limit": 2}
    async with AsyncLocal(settings=settings, transport=httpx.MockTransport(board)) as local:
        report = await local.run_workflow(request)
        assert report.status == "complete" and len(report.rows) == 2
        title = report.rows[0].fields["title"]
        assert title.path == "title"
        assert report.sources[0].provenance is not None
        assert report.sources[0].provenance.source_urls[0].startswith(f"https://{GREENHOUSE_HOST}")
        follow_up = await local.refresh_workflow(report)
        assert follow_up.changes.model_dump() == {
            "added": ["greenhouse:3"],
            "changed": ["greenhouse:1"],
            "removed": ["greenhouse:2"],
            "unobserved": [],
            "unchanged": 0,
        }
    assert len(board.paths) == 2 and all(path.endswith("/jobs") for path in board.paths)


def test_local_read_records(settings):
    board = Board([[(1, "Engineer"), (2, "Engineer II")]])
    call = RecordCall(
        provider="greenhouse", capability="jobs.list", options={"board_token": "sample"}
    )
    with Local(settings=settings, transport=httpx.MockTransport(board)) as local:
        evidence = local.read_records(call, limit=2)
    assert evidence.status == "complete"
    (source,) = evidence.sources
    assert [record.title for record in source.records] == ["Engineer", "Engineer II"]
    assert source.provenance is not None and source.provenance.source_urls


def test_local_read_records_preview_stays_offline(settings):
    call = RecordCall(
        provider="greenhouse", capability="jobs.list", options={"board_token": "sample"}
    )
    with Local(settings=settings, transport=httpx.MockTransport(offline)) as local:
        evidence = local.read_records([call], preview=True)
    assert evidence.status == "preview"
    (source,) = evidence.sources
    assert source.status == "ready" and not source.records


def test_local_close_stops_the_session(settings):
    local = Local(settings=settings, transport=httpx.MockTransport(offline))
    local.close()
    with pytest.raises(RuntimeError, match="closed"):
        local.run_workflow({**HIRING, "preview": True})
    local.close()  # Closing twice stays quiet.


async def test_async_local_close_stops_the_session(settings):
    session = AsyncLocal(settings=settings, transport=httpx.MockTransport(offline))
    async with session:
        pass
    with pytest.raises(RuntimeError, match="closed"):
        await session.run_workflow({**HIRING, "preview": True})
    await session.aclose()  # Closing twice stays quiet.
