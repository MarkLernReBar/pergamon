"""Opt-in live benchmark for the Pergamon gateway over a real localhost uvicorn server.

Run it explicitly (it is never part of the offline test suite):

    uv run python scripts/benchmark_live.py
    uv run python scripts/benchmark_live.py --workers 8 --duration 20 --json bench.json

What it does, in order:

1. Starts the real FastAPI application on an actual uvicorn server bound to
   127.0.0.1 on an ephemeral port. No mock transports anywhere.
2. Probes a modest, diverse sample of known-stable keyless public tasks
   (exact DOI, US nonprofit EIN, NYC open-data rows, ZIP place lookup, museum
   artwork) once each, asserting specific expected facts and provenance. These
   cold calls are the only upstream traffic and they warm the cache with a long
   TTL.
3. Fires concurrent identical cold requests for one further stable DOI and
   verifies same-key cache coalescing: every caller must observe one shared
   execution (identical response bodies and a single distinct ``fetched_at``).
4. Sustains a bounded warm load with configurable concurrent workers and
   duration. Every warm-load response must report ``cache_hit: true``, which
   proves the load never fans out to external services; p50/p95 latencies and
   throughput are measured, not assumed.
5. Reports compact versus full uncompressed response sizes per task, prints a
   JSON summary with measured timings and every failure, and exits non-zero if
   anything failed. No raw upstream bodies are ever printed or written.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import httpx
import uvicorn
from pydantic import JsonValue

from pergamon.app import create_app
from pergamon.config import Settings

CACHE_TTL_SECONDS = 86_400
MAX_WORKERS = 32
MAX_DURATION_SECONDS = 60
MAX_COALESCING_CALLERS = 24
DEFAULT_WORKERS = 4
DEFAULT_DURATION_SECONDS = 10
DEFAULT_COALESCING_CALLERS = 6
HEALTH_TIMEOUT_SECONDS = 30.0
MAX_ERROR_SAMPLES = 20
MAX_ECHO = 120


def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile over observed samples; 0.0 when empty."""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, round((len(ordered) - 1) * pct))
    return ordered[index]


def validate_options(workers: int, duration: float, callers: int) -> list[str]:
    failures: list[str] = []
    if not 1 <= workers <= MAX_WORKERS:
        failures.append(f"workers must be between 1 and {MAX_WORKERS}, got {workers}")
    if not 1 <= duration <= MAX_DURATION_SECONDS:
        failures.append(
            f"duration must be between 1 and {MAX_DURATION_SECONDS} seconds, got {duration}"
        )
    if not 2 <= callers <= MAX_COALESCING_CALLERS:
        failures.append(
            f"coalescing callers must be between 2 and {MAX_COALESCING_CALLERS}, got {callers}"
        )
    return failures


def _echo(value: JsonValue | None) -> str:
    text = json.dumps(value, sort_keys=True, default=str) if value is not None else "missing"
    return text if len(text) <= MAX_ECHO else text[: MAX_ECHO - 3] + "..."


def _dig(payload: dict[str, JsonValue], path: str) -> JsonValue | None:
    """Read a dotted path with numeric list indices; None when anything is absent."""
    current: JsonValue | None = payload
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            current = current[index] if index < len(current) else None
        else:
            return None
    return current


def _eq(
    failures: list[str],
    payload: dict[str, JsonValue],
    path: str,
    expected: JsonValue,
    label: str,
) -> None:
    observed = _dig(payload, path)
    if observed != expected:
        failures.append(f"{label}: {path}={_echo(observed)} expected {_echo(expected)}")


def _contains(
    failures: list[str],
    payload: dict[str, JsonValue],
    path: str,
    expected: str,
    label: str,
) -> None:
    observed = _dig(payload, path)
    if not isinstance(observed, str) or expected.lower() not in observed.lower():
        failures.append(f"{label}: {path}={_echo(observed)} does not contain {expected!r}")


def _between(
    failures: list[str],
    payload: dict[str, JsonValue],
    path: str,
    low: int,
    high: int,
    label: str,
) -> None:
    observed = _dig(payload, path)
    if not isinstance(observed, int) or isinstance(observed, bool) or not low <= observed <= high:
        failures.append(f"{label}: {path}={_echo(observed)} not in [{low}, {high}]")


def _crossref_doi(payload: dict[str, JsonValue]) -> list[str]:
    failures: list[str] = []
    _eq(
        failures,
        payload,
        "data.work.title.0",
        "Nanometre-scale thermometry in a living cell",
        "crossref-doi",
    )
    _eq(failures, payload, "data.work.DOI", "10.1038/nature12373", "crossref-doi")
    _eq(
        failures,
        payload,
        "primitives.0.identifiers.doi",
        "10.1038/nature12373",
        "crossref-doi",
    )
    return failures


def _propublica_ein(payload: dict[str, JsonValue]) -> list[str]:
    failures: list[str] = []
    _contains(failures, payload, "data.record.name", "Ford Foundation", "propublica-ein")
    _eq(
        failures,
        payload,
        "data.record.registration_number",
        "13-1684331",
        "propublica-ein",
    )
    _between(failures, payload, "data.filings_count", 1, 100_000, "propublica-ein")
    return failures


def _nyc_licenses(payload: dict[str, JsonValue]) -> list[str]:
    failures: list[str] = []
    _between(failures, payload, "data.count", 1, 5, "nyc-licenses")
    records = _dig(payload, "data.records")
    if not isinstance(records, list):
        failures.append("nyc-licenses: data.records missing")
        return failures
    if len(records) != _dig(payload, "data.count"):
        failures.append("nyc-licenses: record list length differs from data.count")
    for index, record in enumerate(records):
        if isinstance(record, dict) and record.get("jurisdiction") != "New York City, New York":
            failures.append(f"nyc-licenses: record {index} jurisdiction mismatch")
            break
    return failures


def _zip_place(payload: dict[str, JsonValue]) -> list[str]:
    failures: list[str] = []
    _eq(failures, payload, "data.postal_code", "90210", "zip-place")
    _eq(failures, payload, "data.country", "United States", "zip-place")
    places = _dig(payload, "data.places")
    if not isinstance(places, list) or not any(
        isinstance(place, dict)
        and place.get("place_name") == "Beverly Hills"
        and place.get("state") == "California"
        for place in places
    ):
        failures.append("zip-place: no Beverly Hills, California place in data.places")
    _eq(failures, payload, "primitives.0.name", "Beverly Hills", "zip-place")
    _eq(failures, payload, "primitives.0.kind", "place", "zip-place")
    return failures


def _artic_artwork(payload: dict[str, JsonValue]) -> list[str]:
    failures: list[str] = []
    _contains(failures, payload, "data.item.title", "Water Lilies", "artic-artwork")
    creators = _dig(payload, "data.item.creators")
    if not isinstance(creators, list) or not any(
        isinstance(creator, str) and creator.startswith("Claude Monet") for creator in creators
    ):
        failures.append("artic-artwork: no Claude Monet creator in data.item.creators")
    _eq(
        failures,
        payload,
        "primitives.0.identifiers.artic_artwork",
        "16568",
        "artic-artwork",
    )
    _eq(
        failures,
        payload,
        "data.item.url",
        "https://www.artic.edu/artworks/16568",
        "artic-artwork",
    )
    return failures


@dataclass(frozen=True)
class SampleTask:
    """One known-stable keyless public task with its specific expected facts."""

    name: str
    provider: str
    capability: str
    options: dict[str, JsonValue]
    expected_host: str
    facts: Callable[[dict[str, JsonValue]], list[str]]

    def request(self) -> dict[str, JsonValue]:
        return {
            "provider": self.provider,
            "capability": self.capability,
            "options": self.options,
            "cache_ttl_seconds": CACHE_TTL_SECONDS,
        }


SAMPLE_TASKS: tuple[SampleTask, ...] = (
    SampleTask(
        name="crossref-doi",
        provider="crossref",
        capability="works.get",
        options={"doi": "10.1038/nature12373"},
        expected_host="api.crossref.org",
        facts=_crossref_doi,
    ),
    SampleTask(
        name="propublica-ein",
        provider="propublica-nonprofits",
        capability="organizations.get",
        options={"ein": "131684331"},
        expected_host="projects.propublica.org",
        facts=_propublica_ein,
    ),
    SampleTask(
        name="nyc-licenses",
        provider="business-licenses",
        capability="businesses.search",
        options={"site": "new-york", "query": "COFFEE", "limit": 5},
        expected_host="data.cityofnewyork.us",
        facts=_nyc_licenses,
    ),
    SampleTask(
        name="zip-place",
        provider="zippopotam",
        capability="postal.lookup",
        options={"country": "US", "postal_code": "90210"},
        expected_host="api.zippopotam.us",
        facts=_zip_place,
    ),
    SampleTask(
        name="artic-artwork",
        provider="artic",
        capability="artworks.get",
        options={"artwork_id": 16568},
        expected_host="api.artic.edu",
        facts=_artic_artwork,
    ),
)


def _coalescing_doi(payload: dict[str, JsonValue]) -> list[str]:
    failures: list[str] = []
    _eq(
        failures,
        payload,
        "data.work.title.0",
        "Array programming with NumPy",
        "coalescing-doi",
    )
    _eq(failures, payload, "data.work.DOI", "10.1038/s41586-020-2649-2", "coalescing-doi")
    return failures


COALESCING_TASK = SampleTask(
    name="coalescing-doi",
    provider="crossref",
    capability="works.get",
    options={"doi": "10.1038/s41586-020-2649-2"},
    expected_host="api.crossref.org",
    facts=_coalescing_doi,
)


@dataclass
class ProbeResult:
    name: str
    provider: str
    capability: str
    ok: bool
    cold_ms: float
    full_bytes: int
    compact_bytes: int
    record_count: int
    failures: list[str] = field(default_factory=list)


@dataclass
class CoalescingResult:
    ok: bool
    callers: int
    distinct_fetched_at: int
    identical_results: bool
    wave_ms: float
    cache_hits: int
    cache_misses: int
    failures: list[str] = field(default_factory=list)


@dataclass
class LoadResult:
    workers: int
    duration_s: float
    requests: int
    errors: int
    cache_misses: int
    throughput_rps: float
    p50_ms: float
    p95_ms: float
    mean_ms: float
    error_samples: list[str] = field(default_factory=list)


def summarize_load(
    latencies_ms: Sequence[float],
    errors: Sequence[str],
    cache_misses: int,
    elapsed_s: float,
    workers: int,
) -> LoadResult:
    elapsed = max(elapsed_s, 1e-9)
    return LoadResult(
        workers=workers,
        duration_s=round(elapsed, 3),
        requests=len(latencies_ms),
        errors=len(errors),
        cache_misses=cache_misses,
        throughput_rps=round(len(latencies_ms) / elapsed, 2),
        p50_ms=round(percentile(latencies_ms, 0.50), 2),
        p95_ms=round(percentile(latencies_ms, 0.95), 2),
        mean_ms=round(sum(latencies_ms) / len(latencies_ms), 2) if latencies_ms else 0.0,
        error_samples=list(errors[:MAX_ERROR_SAMPLES]),
    )


class LocalServer:
    """Real uvicorn serving the real application on a 127.0.0.1 port."""

    def __init__(self, port: int = 0) -> None:
        self._server = uvicorn.Server(
            uvicorn.Config(
                create_app(Settings.model_construct()),
                host="127.0.0.1",
                port=port,
                log_level="error",
                access_log=False,
            )
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self.base_url: str | None = None

    def start(self) -> str:
        self._thread.start()
        deadline = time.monotonic() + HEALTH_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if self._server.started:
                servers = getattr(self._server, "servers", None) or []
                if servers:
                    socket = servers[0].sockets[0]
                    port = socket.getsockname()[1]
                    self.base_url = f"http://127.0.0.1:{port}"
                    return self.base_url
            time.sleep(0.05)
        raise RuntimeError("uvicorn server did not start in time")

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)


def _provenance_failures(payload: dict[str, JsonValue], task: SampleTask) -> list[str]:
    failures: list[str] = []
    urls = _dig(payload, "provenance.source_urls")
    if not isinstance(urls, list) or not any(
        isinstance(url, str) and urlsplit(url).hostname == task.expected_host for url in urls
    ):
        failures.append(f"{task.name}: no source_url on host {task.expected_host}")
    _eq(failures, payload, "provenance.upstream_status", 200, task.name)
    _eq(failures, payload, "provenance.cache_hit", False, f"{task.name} cold")
    if _dig(payload, "provenance.fetched_at") is None:
        failures.append(f"{task.name}: provenance.fetched_at missing")
    return failures


async def probe_task(
    client: httpx.AsyncClient,
    task: SampleTask,
) -> ProbeResult:
    """One cold scrape plus one compact records read for size measurement."""
    start = time.perf_counter()
    response = await client.post("/v1/scrape", json=task.request())
    cold_ms = (time.perf_counter() - start) * 1000
    full_bytes = len(response.content)
    failures: list[str] = []
    record_count = 0
    compact_bytes = 0
    if response.status_code != 200:
        detail = ""
        try:
            detail = str(response.json().get("error", {}).get("code", ""))
        except ValueError:
            detail = "unparseable"
        failures.append(f"{task.name}: scrape status {response.status_code} ({detail})")
    else:
        payload = cast("dict[str, JsonValue]", response.json())
        failures.extend(task.facts(payload))
        failures.extend(_provenance_failures(payload, task))

        records_response = await client.post(
            "/v1/records",
            json={
                "calls": [
                    {
                        "provider": task.provider,
                        "capability": task.capability,
                        "options": task.options,
                    }
                ],
                "limit": 3,
            },
        )
        compact_bytes = len(records_response.content)
        if records_response.status_code != 200:
            failures.append(f"{task.name}: records status {records_response.status_code}")
        else:
            records_payload = records_response.json()
            record_count = int(records_payload.get("record_count") or 0)
            first = records_payload.get("sources", [{}])[0]
            if not first.get("provenance", {}).get("cache_hit"):
                failures.append(f"{task.name}: compact did not reuse the cold result")
            if record_count < 1:
                failures.append(f"{task.name}: compact records empty")
    return ProbeResult(
        name=task.name,
        provider=task.provider,
        capability=task.capability,
        ok=not failures,
        cold_ms=round(cold_ms, 1),
        full_bytes=full_bytes,
        compact_bytes=compact_bytes,
        record_count=record_count,
        failures=failures,
    )


def _normalize_result(body_text: str) -> str:
    """Drop provenance.cache_hit, the one field that legitimately differs when a
    caller is served from the cache instead of the shared in-flight execution."""
    payload = json.loads(body_text)
    provenance = payload.get("provenance")
    if isinstance(provenance, dict):
        provenance.pop("cache_hit", None)
    return json.dumps(payload, sort_keys=True)


async def probe_coalescing(
    client: httpx.AsyncClient,
    callers: int,
) -> CoalescingResult:
    """Concurrent identical cold requests for one key must share one execution.

    Evidence: every caller observes the same result once provenance.cache_hit is
    normalized away, and exactly one distinct provenance.fetched_at — a second
    upstream execution would carry its own timestamp at least one host pacing
    interval later.
    """
    request = COALESCING_TASK.request()
    start = time.perf_counter()
    responses = await asyncio.gather(
        *(client.post("/v1/scrape", json=request) for _ in range(callers))
    )
    wave_ms = (time.perf_counter() - start) * 1000
    failures: list[str] = []
    normalized: set[str] = set()
    fetched: set[str] = set()
    cache_hits = 0
    for index, response in enumerate(responses):
        if response.status_code != 200:
            failures.append(f"coalescing: caller {index} status {response.status_code}")
            continue
        payload = response.json()
        normalized.add(_normalize_result(response.text))
        fetched_at = payload.get("provenance", {}).get("fetched_at")
        if not fetched_at:
            failures.append(f"coalescing: caller {index} missing fetch timestamp")
        else:
            fetched.add(str(fetched_at))
        if payload.get("provenance", {}).get("cache_hit"):
            cache_hits += 1
        failures.extend(COALESCING_TASK.facts(payload))
    identical = len(normalized) == 1
    if not identical:
        failures.append("coalescing: response results differ across callers")
    if len(fetched) > 1:
        failures.append(
            f"coalescing: {len(fetched)} distinct fetched_at values imply repeated executions"
        )
    if len(fetched) == 0:
        failures.append("coalescing: no successful caller")
    return CoalescingResult(
        ok=not failures,
        callers=callers,
        distinct_fetched_at=len(fetched),
        identical_results=identical,
        wave_ms=round(wave_ms, 1),
        cache_hits=cache_hits,
        cache_misses=callers - cache_hits,
        failures=failures,
    )


async def run_load(
    client: httpx.AsyncClient,
    tasks: Sequence[SampleTask],
    workers: int,
    duration: float,
) -> LoadResult:
    """Sustained warm load; every response must be a local cache hit."""
    latencies: list[float] = []
    errors: list[str] = []
    misses = 0
    deadline = time.monotonic() + duration
    started = time.perf_counter()

    async def worker(index: int) -> None:
        nonlocal misses
        position = index
        while not errors and time.monotonic() < deadline:
            task = tasks[position % len(tasks)]
            position += workers
            request_start = time.perf_counter()
            try:
                response = await client.post("/v1/scrape", json=task.request())
            except httpx.HTTPError as exc:
                latencies.append((time.perf_counter() - request_start) * 1000)
                errors.append(f"transport error: {type(exc).__name__}")
                continue
            latencies.append((time.perf_counter() - request_start) * 1000)
            if response.status_code != 200:
                errors.append(f"{task.name}: status {response.status_code}")
                continue
            provenance = response.json().get("provenance", {})
            if not provenance.get("cache_hit"):
                misses += 1
                errors.append(f"{task.name}: cache miss during warm load")

    await asyncio.gather(*(worker(index) for index in range(workers)))
    elapsed = time.perf_counter() - started
    return summarize_load(latencies, errors, misses, elapsed, workers)


def build_summary(
    base_url: str,
    probes: Sequence[ProbeResult],
    coalescing: CoalescingResult,
    load: LoadResult,
    workers: int,
    duration: float,
    callers: int,
) -> dict[str, JsonValue]:
    failures = [failure for probe in probes for failure in probe.failures]
    failures.extend(coalescing.failures)
    if load.errors or load.cache_misses or not load.requests:
        failures.append(
            f"warm load: {load.requests} requests, {load.errors} errors, {load.cache_misses} misses"
        )
    full_total = sum(probe.full_bytes for probe in probes)
    compact_total = sum(probe.compact_bytes for probe in probes)
    return {
        "benchmark": "pergamon-live-benchmark",
        "generated_at": datetime.now(UTC).isoformat(),
        "base_url": base_url,
        "ok": not failures,
        "config": {
            "workers": workers,
            "load_seconds": duration,
            "coalescing_callers": callers,
            "cache_ttl_seconds": CACHE_TTL_SECONDS,
        },
        "tasks": [
            {
                "name": probe.name,
                "provider": probe.provider,
                "capability": probe.capability,
                "ok": probe.ok,
                "cold_ms": probe.cold_ms,
                "full_bytes": probe.full_bytes,
                "compact_bytes": probe.compact_bytes,
                "records": probe.record_count,
                "failures": probe.failures,
            }
            for probe in probes
        ],
        "sizes": {
            "full_uncompressed_bytes": full_total,
            "compact_uncompressed_bytes": compact_total,
        },
        "coalescing": {
            "ok": coalescing.ok,
            "callers": coalescing.callers,
            "distinct_fetched_at": coalescing.distinct_fetched_at,
            "identical_results": coalescing.identical_results,
            "wave_ms": coalescing.wave_ms,
            "cache_hits": coalescing.cache_hits,
            "cache_misses": coalescing.cache_misses,
            "failures": coalescing.failures,
        },
        "load": {
            "workers": load.workers,
            "duration_s": load.duration_s,
            "requests": load.requests,
            "errors": load.errors,
            "cache_misses": load.cache_misses,
            "throughput_rps": load.throughput_rps,
            "p50_ms": load.p50_ms,
            "p95_ms": load.p95_ms,
            "mean_ms": load.mean_ms,
            "error_samples": load.error_samples,
        },
        # Every passing probe is exactly one cold upstream call; a proven single
        # coalesced execution adds one more. Warm load adds zero by definition.
        "upstream_cold_calls_lower_bound": sum(1 for probe in probes if probe.ok)
        + (1 if coalescing.distinct_fetched_at == 1 else 0),
        "failures": failures,
    }


async def run_benchmark(
    workers: int,
    duration: float,
    callers: int,
    task_filter: Sequence[str] | None = None,
    port: int = 0,
) -> dict[str, JsonValue]:
    tasks = SAMPLE_TASKS
    if task_filter:
        wanted = set(task_filter)
        tasks = tuple(task for task in SAMPLE_TASKS if task.name in wanted)
        if len(tasks) != len(wanted):
            known = ", ".join(task.name for task in SAMPLE_TASKS)
            raise SystemExit(f"unknown task; known tasks: {known}")
    if not tasks:
        raise SystemExit("no tasks selected")

    server = LocalServer(port=port)
    base_url = server.start()
    try:
        async with httpx.AsyncClient(
            base_url=base_url,
            timeout=60,
            headers={"Accept-Encoding": "identity"},
        ) as client:
            health = await client.get("/healthz")
            if health.status_code != 200 or not health.json().get("providers"):
                raise SystemExit("server health check failed; registry is empty")
            probes = [await probe_task(client, task) for task in tasks]
            coalescing = await probe_coalescing(client, callers)
            if all(probe.ok for probe in probes) and coalescing.ok:
                load = await run_load(client, tasks, workers, duration)
            else:
                load = summarize_load([], ["cold checks failed, load cancelled"], 0, 0, workers)
    finally:
        server.stop()
    return build_summary(base_url, probes, coalescing, load, workers, duration, callers)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=0, help="uvicorn port (0 = ephemeral)")
    parser.add_argument(
        "--workers", type=int, default=DEFAULT_WORKERS, help="concurrent load workers"
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_DURATION_SECONDS,
        help="warm-load duration in seconds",
    )
    parser.add_argument(
        "--coalescing-callers",
        type=int,
        default=DEFAULT_COALESCING_CALLERS,
        help="concurrent identical cold callers for the coalescing probe",
    )
    parser.add_argument(
        "--tasks",
        type=str,
        default="",
        help="comma-separated task names to run (default: all)",
    )
    parser.add_argument("--json", type=Path, default=None, help="write the JSON summary here")
    return parser.parse_args(argv)


async def _async_main(args: argparse.Namespace) -> int:
    validation = validate_options(args.workers, args.duration, args.coalescing_callers)
    if validation:
        for failure in validation:
            print(f"invalid option: {failure}", file=sys.stderr)
        return 2
    task_filter = [name.strip() for name in args.tasks.split(",") if name.strip()] or None
    summary = await run_benchmark(
        workers=args.workers,
        duration=args.duration,
        callers=args.coalescing_callers,
        task_filter=task_filter,
        port=args.port,
    )
    if args.json is not None:
        args.json.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"summary written to {args.json}")
    print(json.dumps(summary, indent=2))
    return 0 if summary["ok"] else 1


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return asyncio.run(_async_main(args))
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
