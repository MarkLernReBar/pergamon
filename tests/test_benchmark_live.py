"""Tests for the live benchmark: aggregation, negative cases, and an opt-in live run.

The default tests are offline: they exercise the benchmark's aggregation,
expected-fact checkers, and coalescing/load evaluation against a tiny local
HTTP server (real sockets, no upstream). Set PERGAMON_BENCHMARK_LIVE=1 to also
run the benchmark end to end against the real gateway and real public sources.
"""

from __future__ import annotations

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import httpx
import pytest
from pydantic import JsonValue

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import benchmark_live  # noqa: E402  (scripts directory is not a package)

COALESCING_BODY = {
    "data": {
        "work": {"title": ["Array programming with NumPy"], "DOI": "10.1038/s41586-020-2649-2"}
    },
    "provenance": {"fetched_at": "2026-01-01T00:00:00+00:00", "cache_hit": False},
}


def _serve(handler: type[BaseHTTPRequestHandler]) -> tuple[HTTPServer, str]:
    server = HTTPServer(("127.0.0.1", 0), handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    return server, f"http://127.0.0.1:{server.server_port}"


class _JsonHandler(BaseHTTPRequestHandler):
    """Serves canned JSON per request; subclasses set the payload and status."""

    payload: dict[str, JsonValue] = {}
    status = 200

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        body = json.dumps(self.payload).encode()
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:  # silence test output
        return


# --------------------------------------------------------------------------- aggregation


def test_percentile_empty_and_known() -> None:
    assert benchmark_live.percentile([], 0.5) == 0.0
    values = [3.0, 1.0, 2.0, 5.0, 4.0]
    assert benchmark_live.percentile(values, 0.5) == 3.0
    assert benchmark_live.percentile(values, 0.0) == 1.0
    assert benchmark_live.percentile(values, 1.0) == 5.0


def test_summarize_load_aggregates() -> None:
    latencies = [10.0, 20.0, 30.0, 40.0, 100.0]
    result = benchmark_live.summarize_load(latencies, ["boom"], 1, 2.0, 4)
    assert result.requests == 5
    assert result.errors == 1
    assert result.cache_misses == 1
    assert result.p50_ms == 30.0
    assert result.p95_ms == 100.0
    assert result.mean_ms == 40.0
    assert result.throughput_rps == 2.5
    assert result.error_samples == ["boom"]


def test_summarize_load_caps_error_samples() -> None:
    errors = [f"e{i}" for i in range(50)]
    result = benchmark_live.summarize_load([1.0], errors, 0, 1.0, 1)
    assert result.errors == 50
    assert len(result.error_samples) == benchmark_live.MAX_ERROR_SAMPLES


def test_validate_options_bounds() -> None:
    assert benchmark_live.validate_options(4, 10, 6) == []
    messages = benchmark_live.validate_options(0, 0, 1)
    assert len(messages) == 3
    assert "workers" in messages[0]
    assert "duration" in messages[1]
    assert "coalescing callers" in messages[2]
    assert benchmark_live.validate_options(
        benchmark_live.MAX_WORKERS + 1,
        benchmark_live.MAX_DURATION_SECONDS + 1,
        benchmark_live.MAX_COALESCING_CALLERS + 1,
    )


# --------------------------------------------------------------------------- fact checkers


def _base_payload(**overrides: JsonValue) -> dict[str, JsonValue]:
    payload: dict[str, JsonValue] = {
        "provenance": {
            "source_urls": ["https://api.crossref.org/works/10.1038%2Fnature12373"],
            "upstream_status": 200,
            "cache_hit": False,
            "fetched_at": "2026-01-01T00:00:00+00:00",
        }
    }
    payload.update(overrides)
    return payload


def test_crossref_facts_accept_and_reject() -> None:
    task = next(t for t in benchmark_live.SAMPLE_TASKS if t.name == "crossref-doi")
    good = _base_payload(
        data={
            "work": {
                "title": ["Nanometre-scale thermometry in a living cell"],
                "DOI": "10.1038/nature12373",
            }
        },
        primitives=[{"identifiers": {"doi": "10.1038/nature12373"}}],
    )
    assert task.facts(good) == []
    bad = _base_payload(
        data={"work": {"title": ["Something else"], "DOI": "10.9999/nope"}},
        primitives=[{"identifiers": {}}],
    )
    failures = task.facts(bad)
    assert len(failures) == 3
    assert all("crossref-doi" in failure for failure in failures)


def test_propublica_facts_reject_wrong_ein_label() -> None:
    task = next(t for t in benchmark_live.SAMPLE_TASKS if t.name == "propublica-ein")
    good = _base_payload(
        data={
            "record": {"name": "Ford Foundation", "registration_number": "13-1684331"},
            "filings_count": 12,
        }
    )
    assert task.facts(good) == []
    bad = _base_payload(
        data={
            "record": {"name": "Other Org", "registration_number": "99-9999999"},
            "filings_count": 0,
        }
    )
    assert len(task.facts(bad)) == 3


def test_nyc_facts_reject_wrong_jurisdiction_and_count() -> None:
    task = next(t for t in benchmark_live.SAMPLE_TASKS if t.name == "nyc-licenses")
    good = _base_payload(
        data={
            "count": 2,
            "records": [
                {"jurisdiction": "New York City, New York"},
                {"jurisdiction": "New York City, New York"},
            ],
        }
    )
    assert task.facts(good) == []
    bad = _base_payload(data={"count": 9, "records": [{"jurisdiction": "Chicago, Illinois"}]})
    failures = task.facts(bad)
    assert len(failures) == 3


def test_zip_and_artic_facts() -> None:
    zip_task = next(t for t in benchmark_live.SAMPLE_TASKS if t.name == "zip-place")
    good = _base_payload(
        data={
            "postal_code": "90210",
            "country": "United States",
            "places": [{"place_name": "Beverly Hills", "state": "California"}],
        },
        primitives=[{"kind": "place", "name": "Beverly Hills"}],
    )
    assert zip_task.facts(good) == []
    assert zip_task.facts(_base_payload(data={"postal_code": "10001", "places": []})) != []

    artic_task = next(t for t in benchmark_live.SAMPLE_TASKS if t.name == "artic-artwork")
    good = _base_payload(
        data={
            "item": {
                "title": "Water Lilies",
                "creators": ["Claude Monet (French, 1840–1926)"],
                "url": "https://www.artic.edu/artworks/16568",
            }
        },
        primitives=[{"identifiers": {"artic_artwork": "16568"}}],
    )
    assert artic_task.facts(good) == []
    assert artic_task.facts(_base_payload(data={"item": {"title": "Other"}})) != []


def test_provenance_checks_detect_missing_host() -> None:
    task = benchmark_live.SAMPLE_TASKS[0]
    assert benchmark_live._provenance_failures(_base_payload(), task) == []
    failures = benchmark_live._provenance_failures(
        _base_payload(
            provenance={
                "source_urls": ["https://example.com/x"],
                "upstream_status": 500,
                "cache_hit": True,
            }
        ),
        task,
    )
    assert len(failures) == 4


# ------------------------------------------------- coalescing and load over real local HTTP


async def test_coalescing_passes_on_identical_shared_body() -> None:
    calls = {"n": 0}

    class Shared(_JsonHandler):
        # Mirrors the gateway: the first caller gets the shared cold execution,
        # later callers are served the cached copy of the same execution
        # (identical except for provenance.cache_hit).
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            calls["n"] += 1
            payload = json.loads(json.dumps(COALESCING_BODY))
            if calls["n"] > 1:
                payload["provenance"]["cache_hit"] = True
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            return

    server, base_url = _serve(Shared)
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=10) as client:
            result = await benchmark_live.probe_coalescing(client, callers=4)
    finally:
        server.shutdown()
    assert result.ok, result.failures
    assert result.distinct_fetched_at == 1
    assert result.identical_results is True
    assert result.callers == 4
    assert result.cache_hits == 3
    assert result.cache_misses == 1


def _coalescing_body_with(execution: int) -> dict[str, JsonValue]:
    body = json.loads(json.dumps(COALESCING_BODY))
    body["provenance"]["fetched_at"] = f"2026-01-01T00:00:{execution:02d}+00:00"
    return body


async def test_coalescing_fails_on_divergent_executions() -> None:
    counter = {"n": 0}

    class Divergent(_JsonHandler):
        def do_POST(self) -> None:  # noqa: D102 - two distinct fetched_at values
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            counter["n"] += 1
            body = _coalescing_body_with(counter["n"])
            encoded = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *args: object) -> None:
            return

    server, base_url = _serve(Divergent)
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=10) as client:
            result = await benchmark_live.probe_coalescing(client, callers=4)
    finally:
        server.shutdown()
    assert not result.ok
    assert result.distinct_fetched_at == 4
    assert result.identical_results is False


async def test_coalescing_fails_on_error_status() -> None:
    class Erroring(_JsonHandler):
        status = 503
        payload = {"error": {"code": "upstream_error"}}

    server, base_url = _serve(Erroring)
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=10) as client:
            result = await benchmark_live.probe_coalescing(client, callers=3)
    finally:
        server.shutdown()
    assert not result.ok
    assert result.distinct_fetched_at == 0


async def test_load_counts_cache_misses_as_errors() -> None:
    task = benchmark_live.SAMPLE_TASKS[0]

    class ColdHandler(_JsonHandler):
        payload = {
            "provider": task.provider,
            "capability": task.capability,
            "data": {},
            "provenance": {"cache_hit": False},
        }

    server, base_url = _serve(ColdHandler)
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=10) as client:
            result = await benchmark_live.run_load(client, [task], workers=2, duration=0.3)
    finally:
        server.shutdown()
    assert result.requests > 0
    assert result.cache_misses == result.requests
    assert result.errors == result.requests
    assert result.error_samples


async def test_load_records_clean_hits() -> None:
    task = benchmark_live.SAMPLE_TASKS[0]

    class WarmHandler(_JsonHandler):
        payload = {
            "provider": task.provider,
            "capability": task.capability,
            "data": {},
            "provenance": {"cache_hit": True},
        }

    server, base_url = _serve(WarmHandler)
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=10) as client:
            result = await benchmark_live.run_load(client, [task], workers=2, duration=0.3)
    finally:
        server.shutdown()
    assert result.requests > 0
    assert result.errors == 0
    assert result.cache_misses == 0
    assert result.throughput_rps > 0


# --------------------------------------------------------------------------- summary hygiene


def test_build_summary_flags_failures_and_no_private_paths() -> None:
    probes = [
        benchmark_live.ProbeResult(
            name="crossref-doi",
            provider="crossref",
            capability="works.get",
            ok=True,
            cold_ms=100.0,
            full_bytes=1000,
            compact_bytes=300,
            record_count=1,
        ),
        benchmark_live.ProbeResult(
            name="zip-place",
            provider="zippopotam",
            capability="postal.lookup",
            ok=False,
            cold_ms=50.0,
            full_bytes=10,
            compact_bytes=0,
            record_count=0,
            failures=["zip-place: data.postal_code=missing expected '90210'"],
        ),
    ]
    coalescing = benchmark_live.CoalescingResult(
        ok=False,
        callers=6,
        distinct_fetched_at=2,
        identical_results=False,
        wave_ms=100.0,
        cache_hits=0,
        cache_misses=6,
        failures=["coalescing: response bodies differ across callers"],
    )
    load = benchmark_live.summarize_load([1.0, 2.0], [], 0, 2.0, 2)
    summary = benchmark_live.build_summary(
        "http://127.0.0.1:9000", probes, coalescing, load, 2, 10.0, 6
    )
    assert summary["ok"] is False
    assert len(summary["failures"]) == 2
    assert summary["sizes"]["full_uncompressed_bytes"] == 1010
    assert summary["sizes"]["compact_uncompressed_bytes"] == 300
    assert summary["upstream_cold_calls_lower_bound"] == 1  # one passing probe; coalescing unproven
    text = json.dumps(summary)
    assert "thread-storage" not in text
    assert "127.0.0.1" in text


def test_cli_rejects_invalid_options_without_server(capsys) -> None:
    exit_code = benchmark_live.main(
        ["--workers", "0", "--duration", "10", "--coalescing-callers", "6"]
    )
    assert exit_code == 2
    assert "invalid option" in capsys.readouterr().err


# --------------------------------------------------------------------------- opt-in live run


@pytest.mark.skipif(
    not os.environ.get("PERGAMON_BENCHMARK_LIVE"),
    reason="live benchmark is opt-in; set PERGAMON_BENCHMARK_LIVE=1",
)
async def test_live_benchmark_end_to_end(tmp_path) -> None:
    summary = await benchmark_live.run_benchmark(workers=2, duration=3, callers=4)
    out = tmp_path / "live-summary.json"
    out.write_text(json.dumps(summary, indent=2, sort_keys=True))
    assert summary["ok"], summary["failures"]
    assert len(summary["tasks"]) == len(benchmark_live.SAMPLE_TASKS)
    assert summary["coalescing"]["distinct_fetched_at"] == 1
    assert summary["load"]["errors"] == 0
    assert summary["load"]["cache_misses"] == 0
    assert summary["load"]["requests"] > 0
    for task in summary["tasks"]:
        assert task["full_bytes"] > task["compact_bytes"] > 0


def test_warm_failure_cannot_produce_a_passing_benchmark():
    wave = benchmark_live.CoalescingResult(True, 3, 1, True, 100, 2, 1)
    for result in (
        benchmark_live.summarize_load([10.0], ["cache miss"], 1, 1, 1),
        benchmark_live.summarize_load([], [], 0, 1, 1),
    ):
        summary = benchmark_live.build_summary("http://localhost", [], wave, result, 1, 1, 3)
        assert not summary["ok"] and summary["failures"]
