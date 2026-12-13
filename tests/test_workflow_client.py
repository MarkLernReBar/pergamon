"""Exercise the workflow client methods over httpx transports with realistic payloads.

The server routes are wired separately, so every response here is a hand-built JSON body that
follows the public WorkflowInfo and WorkflowReport contracts. The tests check what the client
sends, what it refuses to send, and what it makes of each kind of answer.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Callable

import httpx
import pytest
from pydantic import JsonValue

from pergamon.client import (
    AsyncClient,
    Client,
    ClientError,
    WorkflowRejected,
    WorkflowUnavailable,
)
from pergamon.errors import InvalidOptions
from pergamon.tables import digest
from pergamon.workflow_models import Paper, PaperInputs, WorkflowInfo, WorkflowReport

DOI = "10.1038/nature12373"
TITLE = "Nanometre-scale thermometry in a living cell"
Handler = Callable[[httpx.Request], httpx.Response]


def paper() -> Paper:
    return Paper(workflow="paper", inputs=PaperInputs(doi=DOI))


def snapshot(title: str) -> dict[str, JsonValue]:
    return {
        "query_hash": paper().query_hash(),
        "entries": {DOI: digest({"title": title})},
        "exhaustive": False,
    }


def report_body(
    *,
    status: str = "complete",
    title: str = TITLE,
    recipe: dict[str, JsonValue] | None = None,
    changes: dict[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    """What POST /v1/workflows/run returns for the DOI paper workflow."""
    recipe = recipe or {"workflow": "paper", "inputs": {"doi": DOI}, "limit": 5}
    body: dict[str, JsonValue] = {
        "status": status,
        "guidance": "Review the cited fields.",
        "recipe": recipe,
        "coverage": {"scope": "One paper by DOI", "exhaustive": True, "limitations": []},
    }
    if status == "preview":
        body["calls"] = [
            {"provider": "crossref", "capability": "works.get", "options": {"doi": DOI}}
        ]
        return body
    body["sources"] = [
        {
            "call": {"provider": "crossref", "capability": "works.get", "options": {"doi": DOI}},
            "status": "ok",
            "provenance": {
                "source_urls": [f"https://api.crossref.org/works/{DOI}"],
                "fetched_at": "2026-12-13T10:00:00Z",
                "upstream_status": 200,
                "attribution": "Crossref",
            },
            "records": [
                {
                    "id": DOI,
                    "kind": "publication",
                    "title": title,
                    "identifiers": {"doi": DOI},
                    "facts": {"year": 2013},
                }
            ],
        }
    ]
    if status in ("complete", "partial"):
        body["rows"] = [
            {
                "key": DOI,
                "fields": {
                    "title": {"value": title, "source": 0, "record_id": DOI, "path": "title"},
                    "year": {
                        "value": 2013,
                        "source": 0,
                        "record_id": DOI,
                        "path": "facts.year",
                    },
                },
            }
        ]
        body["snapshot"] = snapshot(title)
    if changes is not None:
        body["changes"] = changes
    return body


def info_body() -> list[dict[str, JsonValue]]:
    return [
        {
            "id": "paper",
            "title": "Paper by DOI",
            "scope": "One publication",
            "limitations": ["Citations are not counted."],
            "input_schema": {"type": "object", "required": ["doi"]},
            "example": {"workflow": "paper", "inputs": {"doi": DOI}, "limit": 5},
        }
    ]


def recording(handler: Handler) -> tuple[Handler, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    return wrapped, seen


def client_for(handler: Handler) -> Client:
    return Client(transport=httpx.MockTransport(handler))


def test_list_workflows_returns_typed_infos():
    handler, seen = recording(lambda r: httpx.Response(200, json=info_body()))
    with client_for(handler) as client:
        infos = client.list_workflows()
    assert [r.method for r in seen] == ["GET"] and seen[0].url.path == "/v1/workflows"
    (info,) = infos
    assert isinstance(info, WorkflowInfo)
    assert info.id == "paper" and info.limitations == ["Citations are not counted."]
    assert isinstance(info.example, Paper) and info.example.inputs.doi == DOI


def test_run_workflow_sends_the_validated_body_for_a_typed_request():
    handler, seen = recording(lambda r: httpx.Response(200, json=report_body()))
    with client_for(handler) as client:
        report = client.run_workflow(paper())
    (request,) = seen
    assert request.method == "POST" and request.url.path == "/v1/workflows/run"
    assert json.loads(request.content) == {
        "workflow": "paper",
        "inputs": {"doi": DOI},
        "limit": 5,
        "preview": False,
        "fresh": False,
    }
    assert isinstance(report, WorkflowReport) and report.status == "complete"
    assert report.rows[0].fields["title"].value == TITLE
    source = report.sources[report.rows[0].fields["title"].source]
    assert source.provenance is not None and source.provenance.attribution == "Crossref"


def test_dict_request_is_decoded_locally_and_matches_the_typed_one():
    handler, seen = recording(lambda r: httpx.Response(200, json=report_body()))
    raw: dict[str, JsonValue] = {
        "workflow": "paper",
        "inputs": {"doi": f"https://doi.org/{DOI.upper()}"},
    }
    with client_for(handler) as client:
        client.run_workflow(raw)
        client.run_workflow(paper())
    first, second = (json.loads(r.content) for r in seen)
    assert first == second
    assert first["inputs"] == {"doi": DOI}


def test_preview_has_no_rows_or_sources_and_cannot_be_exported():
    handler, seen = recording(lambda r: httpx.Response(200, json=report_body(status="preview")))
    request: dict[str, JsonValue] = {
        "workflow": "paper",
        "inputs": {"doi": DOI},
        "preview": True,
    }
    with client_for(handler) as client:
        report = client.run_workflow(request)
        assert json.loads(seen[0].content)["preview"] is True
        assert report.status == "preview" and report.rows == [] and report.sources == []
        assert [c.provider for c in report.calls] == ["crossref"]
        with pytest.raises(InvalidOptions, match="No research rows"):
            client.workflow_csv(report)
        with pytest.raises(InvalidOptions, match="saved workflow result"):
            client.refresh_workflow(report)
    assert len(seen) == 1


def test_empty_and_failed_statuses_come_back_as_reports():
    for status in ("empty", "failed"):
        handler, _ = recording(lambda r, s=status: httpx.Response(200, json=report_body(status=s)))
        with client_for(handler) as client:
            report = client.run_workflow(paper())
        assert report.status == status and report.rows == []


def test_workflow_csv_renders_the_held_report_without_a_request():
    handler, seen = recording(lambda r: httpx.Response(200, json=report_body()))
    with client_for(handler) as client:
        report = client.run_workflow(paper())
        text = client.workflow_csv(report)
    assert len(seen) == 1
    (row,) = list(csv.DictReader(io.StringIO(text)))
    assert row["row_key"] == DOI and row["title"] == TITLE and row["year"] == "2013"
    assert row["research_status"] == "complete" and row["scope"] == "One paper by DOI"


def test_edited_evidence_cannot_be_exported_or_refreshed_as_a_publisher_result():
    handler, seen = recording(lambda r: httpx.Response(200, json=report_body()))
    with client_for(handler) as client:
        report = client.run_workflow(paper())
        report.rows[0].fields["title"].value = "Unsourced replacement"
        with pytest.raises(InvalidOptions, match="cited record"):
            client.workflow_csv(report)
        with pytest.raises(InvalidOptions, match="cited record"):
            client.refresh_workflow(report)
    assert len(seen) == 1


def test_saved_snapshot_must_identify_the_rows_in_the_report():
    body = report_body()
    body["snapshot"]["entries"] = {"unrelated": "a" * 64}
    with client_for(lambda r: httpx.Response(200, json=body)) as client:
        with pytest.raises(ClientError, match="snapshot"):
            client.run_workflow(paper())


def test_refresh_sends_the_snapshot_as_a_fresh_re_read_and_returns_changes():
    renamed = "Nanometre-scale thermometry (corrected)"
    changes: dict[str, JsonValue] = {
        "added": [],
        "changed": [DOI],
        "removed": [],
        "unobserved": [],
        "unchanged": 0,
    }
    replies = iter(
        [
            report_body(),
            report_body(title=renamed, changes=changes),
        ]
    )
    handler, seen = recording(lambda r: httpx.Response(200, json=next(replies)))
    with client_for(handler) as client:
        original = client.run_workflow(paper())
        refreshed = client.refresh_workflow(original)
    body = json.loads(seen[1].content)
    assert body["fresh"] is True and body["preview"] is False
    assert body["previous"] == snapshot(TITLE)
    assert body["workflow"] == "paper" and body["inputs"] == {"doi": DOI} and body["limit"] == 5
    assert refreshed.changes is not None and refreshed.changes.changed == [DOI]
    assert refreshed.rows[0].fields["title"].value == renamed


def test_a_snapshot_from_another_workflow_is_refused_before_any_request():
    handler, seen = recording(lambda r: httpx.Response(500))
    other = paper().model_dump(mode="json")
    other["inputs"] = {"doi": "10.1000/xyz123"}
    other["previous"] = snapshot(TITLE)
    with client_for(handler) as client:
        with pytest.raises(InvalidOptions, match="original workflow"):
            client.run_workflow(other)
    assert seen == []


@pytest.mark.parametrize(
    ("request_body", "problem"),
    [
        ({"workflow": "unknown", "inputs": {}}, "Invalid workflow request"),
        ({"workflow": "paper", "inputs": {"doi": "not a doi"}}, "Supply a DOI"),
        ({"workflow": "paper", "inputs": {"doi": DOI}, "limit": 0}, "limit"),
        ({"workflow": "paper", "inputs": {"doi": DOI}, "limit": 21}, "limit"),
        ({"workflow": "paper", "inputs": {"doi": DOI, "extra": 1}}, "extra"),
        ({"workflow": "paper"}, "inputs"),
        ({}, "Invalid workflow request"),
    ],
)
def test_invalid_requests_fail_before_any_request(request_body, problem):
    handler, seen = recording(lambda r: httpx.Response(500))
    with client_for(handler) as client:
        with pytest.raises(InvalidOptions, match="Invalid workflow request") as error:
            client.run_workflow(request_body)
    assert problem in str(error.value)
    assert "--ask" not in str(error.value)
    assert seen == []


def test_a_request_that_is_neither_typed_nor_a_dict_is_refused():
    handler, seen = recording(lambda r: httpx.Response(500))
    with client_for(handler) as client:
        with pytest.raises(InvalidOptions, match="typed request"):
            client.run_workflow("paper")  # type: ignore[arg-type]
    assert seen == []


def test_an_edited_typed_request_is_revalidated():
    request = paper()
    request.limit = 99
    handler, seen = recording(lambda r: httpx.Response(500))
    with client_for(handler) as client:
        with pytest.raises(InvalidOptions, match="limit"):
            client.run_workflow(request)
    assert seen == []


def test_unavailable_routes_never_point_at_ask():
    for status in (404, 405):
        with client_for(lambda r, s=status: httpx.Response(s, json={})) as client:
            for call in (
                client.list_workflows,
                lambda c=client: c.run_workflow(paper()),
            ):
                with pytest.raises(WorkflowUnavailable) as error:
                    call()
                assert "--ask" not in str(error.value)
                assert "/v1/workflows" in str(error.value)
                assert error.value.upstream_status == status


def test_rejected_request_keeps_the_server_envelope():
    def reject(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "success": False,
                "error": {
                    "code": "invalid_options",
                    "message": "Refresh requires the original workflow, inputs and limit.",
                    "details": [{"loc": ["inputs", "doi"]}],
                },
                "request_id": "req-wf-1",
            },
        )

    with client_for(reject) as client:
        with pytest.raises(WorkflowRejected) as error:
            client.run_workflow(paper())
    message = str(error.value)
    assert isinstance(error.value, InvalidOptions) and isinstance(error.value, ClientError)
    assert "invalid_options" in message and "req-wf-1" in message
    assert "workflow name" in message and "--ask" not in message
    assert error.value.details == [{"loc": ["inputs", "doi"]}]


def test_server_errors_keep_code_request_id_and_retry_hint():
    def busy(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            json={
                "success": False,
                "error": {
                    "code": "upstream_unavailable",
                    "message": "Crossref is not answering.",
                    "retryable": True,
                    "upstream_status": 502,
                },
                "request_id": "req-wf-2",
            },
        )

    with client_for(busy) as client:
        with pytest.raises(ClientError) as error:
            client.run_workflow(paper())
    assert not isinstance(error.value, WorkflowRejected)
    assert "upstream_unavailable" in str(error.value) and "req-wf-2" in str(error.value)
    assert "Retry later" in str(error.value) and error.value.upstream_status == 502


def test_unreachable_server_explains_how_to_start_one_without_ask():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with client_for(refuse) as client:
        for call in (client.list_workflows, lambda: client.run_workflow(paper())):
            with pytest.raises(ClientError) as error:
                call()
            assert "pergamon serve" in str(error.value) and "--ask" not in str(error.value)
            assert "connection refused" in str(error.value)


def test_unusable_bodies_raise_actionable_errors():
    with client_for(lambda r: httpx.Response(200, text="<html>")) as client:
        with pytest.raises(ClientError, match="not JSON"):
            client.run_workflow(paper())
        with pytest.raises(ClientError, match="not JSON"):
            client.list_workflows()
    with client_for(lambda r: httpx.Response(200, json={"status": "complete"})) as client:
        with pytest.raises(ClientError, match="workflow report that does not match"):
            client.run_workflow(paper())
    with client_for(lambda r: httpx.Response(200, json={"id": "paper"})) as client:
        with pytest.raises(ClientError, match="workflow list that does not match"):
            client.list_workflows()
    with client_for(lambda r: httpx.Response(502)) as client:
        with pytest.raises(ClientError, match="without a Pergamon error envelope") as error:
            client.run_workflow(paper())
    assert "/v1/workflows/run" in str(error.value)


def test_reports_that_break_the_contract_are_not_passed_on():
    unsupported = report_body(status="empty")
    unsupported["status"] = "unsupported"
    rows_without_status = report_body()
    rows_without_status["status"] = "empty"
    other_recipe = report_body()
    other_recipe["snapshot"] = {**snapshot(TITLE), "query_hash": "0" * 64}
    for body in (unsupported, rows_without_status, other_recipe):
        with client_for(lambda r, b=body: httpx.Response(200, json=b)) as client:
            with pytest.raises(ClientError, match="does not match the public contract"):
                client.run_workflow(paper())


async def test_async_client_matches_the_sync_workflow():
    replies = iter(
        [
            httpx.Response(200, json=info_body()),
            httpx.Response(200, json=report_body(status="preview")),
            httpx.Response(200, json=report_body()),
            httpx.Response(200, json=report_body(title="Renamed")),
        ]
    )
    handler, seen = recording(lambda r: next(replies))
    async with AsyncClient(transport=httpx.MockTransport(handler)) as client:
        (info,) = await client.list_workflows()
        assert info.id == "paper"
        preview = await client.run_workflow(
            {"workflow": "paper", "inputs": {"doi": DOI}, "preview": True}
        )
        assert preview.status == "preview" and preview.rows == []
        report = await client.run_workflow(paper())
        assert "Nanometre" in client.workflow_csv(report)
        refreshed = await client.refresh_workflow(report)
        assert refreshed.rows[0].fields["title"].value == "Renamed"
        with pytest.raises(InvalidOptions, match="saved workflow result"):
            await client.refresh_workflow(preview)
        with pytest.raises(InvalidOptions, match="Invalid workflow request"):
            await client.run_workflow({"workflow": "paper", "inputs": {}})
    assert [(r.method, r.url.path) for r in seen] == [
        ("GET", "/v1/workflows"),
        ("POST", "/v1/workflows/run"),
        ("POST", "/v1/workflows/run"),
        ("POST", "/v1/workflows/run"),
    ]
    assert json.loads(seen[3].content)["previous"] == snapshot(TITLE)


async def test_async_errors_never_point_at_ask():
    async def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async with AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(404, json={}))
    ) as client:
        with pytest.raises(WorkflowUnavailable) as missing:
            await client.list_workflows()
        with pytest.raises(WorkflowUnavailable):
            await client.run_workflow(paper())
    assert "--ask" not in str(missing.value)
    async with AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        with pytest.raises(ClientError) as down:
            await client.run_workflow(paper())
        with pytest.raises(ClientError):
            await client.list_workflows()
    assert "--ask" not in str(down.value) and "pergamon serve" in str(down.value)
