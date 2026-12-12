"""Exercise the Python question client against real HTTP and the shared contracts."""

from __future__ import annotations

import csv
import io
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from threading import Thread

import httpx
import pytest
import uvicorn

from pergamon.app import create_app
from pergamon.client import (
    AskUnavailable,
    AsyncClient,
    Client,
    ClientError,
    QuestionRejected,
)
from pergamon.config import Settings
from pergamon.errors import InvalidOptions
from pergamon.questions import Report

EIN_Q = "Which charity holds EIN 13-1684331?"
UNSUPPORTED_Q = "What is the airspeed velocity of an unladen swallow?"
EIN_PAYLOAD = {
    "organization": {
        "ein": 131684331,
        "name": "Ford Foundation",
        "city": "New York",
        "state": "NY",
    }
}


def test_client_distribution_declares_inline_types():
    assert files("pergamon").joinpath("py.typed").is_file()


class Upstream:
    """Mock ProPublica detail endpoint, counting every read."""

    def __init__(self, name: str = "Ford Foundation") -> None:
        self.name = name
        self.reads = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("131684331.json"), request.url
        self.reads += 1
        body = json.loads(json.dumps(EIN_PAYLOAD))
        body["organization"]["name"] = self.name
        return httpx.Response(200, json=body)


def question_app(*, enable_ask: bool, upstream: Upstream | None = None):
    return create_app(
        Settings(
            enable_ask=enable_ask,
            min_host_interval_seconds=0,
            request_timeout_seconds=10,
            default_cache_ttl_seconds=0,
        ),
        http_transport=httpx.MockTransport(upstream or Upstream()),
        resolve_dns=False,
    )


@contextmanager
def serving(app) -> Iterator[str]:
    """Run a temporary loopback server and shut it down like any uvicorn process."""
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
    )
    worker = Thread(target=server.run, daemon=True)
    worker.start()
    deadline = time.monotonic() + 15
    try:
        while not server.started:
            if time.monotonic() > deadline:
                raise AssertionError("The temporary server did not start")
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        worker.join(timeout=15)
        assert not worker.is_alive(), "The temporary server did not stop"


def test_ask_returns_cited_rows():
    upstream = Upstream()
    with serving(question_app(enable_ask=True, upstream=upstream)) as base_url:
        with Client(base_url) as client:
            report = client.ask(EIN_Q)
    assert report.status == "complete"
    assert report.coverage.scope == "US nonprofit registration by EIN"
    (row,) = report.rows
    title = row.fields["title"]
    assert title.value == "Ford Foundation" and title.path == "title"
    source = report.sources[title.source]
    assert source.provenance is not None
    assert source.provenance.source_urls[0].endswith("131684331.json")
    assert source.provenance.attribution and source.provenance.fetched_at
    assert upstream.reads == 1


def test_preview_plans_the_same_lookup_without_fetching():
    upstream = Upstream()
    with serving(question_app(enable_ask=True, upstream=upstream)) as base_url:
        with Client(base_url) as client:
            report = client.preview(EIN_Q)
    assert report.status == "preview"
    assert [call.options for call in report.calls] == [{"ein": "131684331"}]
    assert report.sources == [] and report.rows == []
    assert upstream.reads == 0


def test_csv_exports_a_saved_report_without_refetching():
    upstream = Upstream()
    with serving(question_app(enable_ask=True, upstream=upstream)) as base_url:
        with Client(base_url) as client:
            report = client.ask(EIN_Q)
            reads = upstream.reads
            text = client.csv(report)
            assert upstream.reads == reads
    (row,) = list(csv.DictReader(io.StringIO(text)))
    assert row["row_key"] == report.rows[0].key
    assert row["title"] == "Ford Foundation"
    assert row["research_status"] == "complete"
    assert row["scope"]


def test_refresh_rereads_and_reports_changes():
    upstream = Upstream()
    with serving(question_app(enable_ask=True, upstream=upstream)) as base_url:
        with Client(base_url) as client:
            original = client.ask(EIN_Q)
            upstream.name = "Renamed Foundation"
            refreshed = client.refresh(original)
    assert upstream.reads == 2
    assert refreshed.changes is not None
    assert refreshed.changes.changed == [original.rows[0].key]
    assert refreshed.changes.removed == [] and refreshed.changes.unchanged == 0
    assert refreshed.rows[0].fields["title"].value == "Renamed Foundation"
    assert refreshed.status == "complete"


def test_refresh_requires_a_snapshot():
    upstream = Upstream()
    with serving(question_app(enable_ask=True, upstream=upstream)) as base_url:
        with Client(base_url) as client:
            preview = client.preview(EIN_Q)
            with pytest.raises(InvalidOptions, match="saved result with a snapshot"):
                client.refresh(preview)
    assert upstream.reads == 0


def test_unsupported_question_is_surfaced_not_raised():
    with serving(question_app(enable_ask=True)) as base_url:
        with Client(base_url) as client:
            report = client.ask(UNSUPPORTED_Q)
            assert report.status == "unsupported"
            assert report.rows == [] and report.sources == []
            assert report.guidance
            with pytest.raises(InvalidOptions, match="No research rows"):
                client.csv(report)


def test_partial_status_and_limitations_are_kept():
    upstream = Upstream()
    with serving(question_app(enable_ask=True, upstream=upstream)) as base_url:
        with Client(base_url) as client:
            complete = client.ask(EIN_Q)

    body = complete.model_dump(mode="json", exclude_none=True)
    body["status"] = "partial"
    body["coverage"]["exhaustive"] = False
    body["coverage"]["limitations"] = ["Some requested sources returned no records."]
    body.pop("snapshot")
    payload = Report.model_validate(body).model_dump(mode="json", exclude_none=True)

    def replay(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with Client(transport=httpx.MockTransport(replay)) as client:
        report = client.ask(EIN_Q)
    assert report.status == "partial"
    assert report.coverage.limitations == ["Some requested sources returned no records."]
    assert report.rows[0].fields["title"].value == "Ford Foundation"


def test_server_without_ask_explains_how_to_enable_it():
    with serving(question_app(enable_ask=False)) as base_url:
        with Client(base_url) as client:
            with pytest.raises(AskUnavailable) as error:
                client.ask(EIN_Q)
    assert "--ask" in str(error.value) and "PERGAMON_ENABLE_ASK=true" in str(error.value)


def test_rejected_options_keep_the_server_envelope():
    def reject(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                "success": False,
                "error": {
                    "code": "invalid_options",
                    "message": "Refresh requires the original question and result limits.",
                },
                "request_id": "req-123",
            },
        )

    with Client(transport=httpx.MockTransport(reject)) as client:
        with pytest.raises(QuestionRejected) as error:
            client.ask(EIN_Q)
    message = str(error.value)
    assert isinstance(error.value, InvalidOptions)
    assert "invalid_options" in message and "req-123" in message
    assert "limit (1-200)" in message


def test_invalid_options_fail_before_any_request():
    requests: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    with Client(transport=httpx.MockTransport(record)) as client:
        for options in ({"limit": 0}, {"max_calls": 0}, {"limit": 201}):
            with pytest.raises(InvalidOptions, match="Invalid question request"):
                client.ask(EIN_Q, **options)
        with pytest.raises(InvalidOptions):
            client.ask("   ")
    assert requests == []


def test_unreachable_server_explains_how_to_start_one():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with Client(transport=httpx.MockTransport(refuse)) as client:
        with pytest.raises(ClientError) as error:
            client.ask(EIN_Q)
    assert "pergamon serve --ask" in str(error.value)


def test_unusable_response_bodies_raise_actionable_errors():
    with Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>"))) as c:
        with pytest.raises(ClientError, match="not JSON"):
            c.ask(EIN_Q)
    with Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"status": "complete"}))
    ) as c:
        with pytest.raises(ClientError, match="does not match the public contract"):
            c.ask(EIN_Q)
    with Client(transport=httpx.MockTransport(lambda r: httpx.Response(503))) as c:
        with pytest.raises(ClientError, match="without a Pergamon error envelope"):
            c.ask(EIN_Q)


async def test_async_client_matches_the_sync_workflow():
    upstream = Upstream()
    with serving(question_app(enable_ask=True, upstream=upstream)) as base_url:
        async with AsyncClient(base_url) as client:
            preview = await client.preview(EIN_Q)
            assert preview.status == "preview" and upstream.reads == 0
            report = await client.ask(EIN_Q)
            assert report.status == "complete"
            assert report.rows[0].fields["title"].value == "Ford Foundation"
            reads = upstream.reads
            export = client.csv(report)
            assert "Ford Foundation" in export
            assert upstream.reads == reads
            upstream.name = "Renamed Foundation"
            refreshed = await client.refresh(report)
            assert refreshed.changes is not None
            assert refreshed.changes.changed == [report.rows[0].key]
            closed = AsyncClient(
                transport=httpx.MockTransport(lambda r: httpx.Response(404, json={}))
            )
            async with closed:
                with pytest.raises(AskUnavailable, match="--ask"):
                    await closed.ask(EIN_Q)


@pytest.mark.skipif(
    not os.environ.get("PERGAMON_LIVE_CLIENT"),
    reason="live question client proof is opt-in; set PERGAMON_LIVE_CLIENT=1",
)
def test_live_ein_question_through_the_public_client():
    with serving(create_app(Settings(enable_ask=True))) as base_url:
        with Client(base_url, timeout=120) as client:
            preview = client.preview(EIN_Q)
            assert preview.status == "preview" and preview.sources == []
            report = client.ask(EIN_Q)
            assert report.status == "complete", report.guidance
            (row,) = report.rows
            assert row.fields["title"].value == "Ford Foundation"
            source = report.sources[row.fields["title"].source]
            assert source.provenance is not None
            assert source.provenance.source_urls[0].endswith("131684331.json")
            assert source.provenance.fetched_at
            refreshed = client.refresh(report)
            assert refreshed.changes is not None
            assert refreshed.changes.changed == []
            assert refreshed.changes.unchanged == 1
            export = client.csv(report)
            assert "Ford Foundation" in export and "research_status" in export.splitlines()[0]
            unsupported = client.ask(UNSUPPORTED_Q)
            assert unsupported.status == "unsupported" and unsupported.rows == []
