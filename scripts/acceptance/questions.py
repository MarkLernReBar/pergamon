"""Run a frozen, question-only evaluation against an installed release on real sockets."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import socket
import statistics
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import ParamSpec
from urllib.parse import urlsplit

import httpx
import uvicorn
from checks import Answer, Case, Control, baseline_answer, inspect_answer, load_suite
from pydantic import BaseModel, Field, ValidationError

from pergamon import __version__
from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.http import HttpResult
from pergamon.planning import TaskPlan
from pergamon.research import Evidence


@dataclass
class Wire:
    hosts: list[str] = field(default_factory=list)
    guard: bool = False
    successful: set[tuple[str, int]] = field(default_factory=set)
    started: datetime = field(default_factory=lambda: datetime.now(UTC))

    async def received(self, response: httpx.Response) -> None:
        if response.is_success:
            self.successful.add((str(response.url), response.status_code))

    def verify(self, answer: Answer) -> list[str]:
        """Check source URLs against actual gateway traffic, including earlier cached reads."""
        errors = []
        now = datetime.now(UTC)
        for index, source in enumerate(answer.sources):
            p = source.provenance
            if source.status != "ok" or not p:
                continue
            if not p.fetched_at.tzinfo or not self.started <= p.fetched_at <= now:
                errors.append(f"bad-citation:{index}/outside-run")
            if not p.source_urls or any(
                (url, p.upstream_status) not in self.successful for url in p.source_urls
            ):
                errors.append(f"bad-citation:{index}/unobserved-url")
        return errors

    async def count(self, request: httpx.Request) -> None:
        self.hosts.append(request.url.host)
        if self.guard:
            raise RuntimeError("Control attempted to contact a publisher")


_Args = ParamSpec("_Args")


def _observe_html(
    request: Callable[_Args, Awaitable[HttpResult]], wire: Wire
) -> Callable[_Args, Awaitable[HttpResult]]:
    """Directory reads use the browser transport and bypass httpx event hooks."""
    async def observed(*args: _Args.args, **kwargs: _Args.kwargs) -> HttpResult:
        if wire.guard:
            raise RuntimeError("Control attempted to contact a publisher")
        result = await request(*args, **kwargs)
        wire.hosts.append(urlsplit(result.url).hostname or "")
        if 200 <= result.status_code < 300:
            wire.successful.add((result.url, result.status_code))
        return result
    return observed


@asynccontextmanager
async def server(baseline: bool) -> AsyncIterator[tuple[httpx.AsyncClient, Wire]]:
    settings = Settings(_env_file=None, redis_url=None, default_cache_ttl_seconds=600)
    if not baseline:
        settings.enable_ask = True
    app = create_app(settings)
    tracker = Wire()
    app.state.http._client.event_hooks["request"].append(tracker.count)
    app.state.http._client.event_hooks["response"].append(tracker.received)
    if hasattr(app.state.http, "_browser_request_once"):
        app.state.http._browser_request_once = _observe_html(
            app.state.http._browser_request_once, tracker
        )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        instance = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        running = asyncio.create_task(instance.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(15):
                while not instance.started:
                    if running.done():
                        await running
                        raise RuntimeError("Server exited before startup")
                    await asyncio.sleep(0.025)
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", timeout=125, trust_env=False
            ) as client:
                info = (await client.get("/healthz")).raise_for_status().json()
                if info["version"] != __version__ or (baseline and __version__ != "0.3.0"):
                    raise RuntimeError("Incorrect installed release")
                yield client, tracker
        finally:
            instance.should_exit = True
            await running


class Receipt(BaseModel, extra="forbid"):
    id: str
    domain: str
    status: str
    elapsed_ms: float
    hosts: list[str]
    response_bytes: int
    response_tokens: int | None
    source_hits: int = 0
    evidence_hash: str | None = None
    answer_ids: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)


async def probe(
    client: httpx.AsyncClient,
    wire: Wire,
    case: Case | Control,
    baseline: bool,
    token_count: bool,
    raw: Path | None,
) -> Receipt:
    wire.hosts.clear()
    control = isinstance(case, Control)
    wire.guard = control
    payloads: list[bytes] = []
    status = "error"
    answer: Answer | None = None
    issues: list[str] = []
    started = time.perf_counter()
    try:
        if baseline:
            plan_response = await client.post(
                "/v1/plan", json={"task": case.question, "candidates": 3}
            )
            payloads.append(plan_response.content)
            plan = TaskPlan.model_validate_json(plan_response.raise_for_status().content)
            if not plan.calls:
                status = "unsupported" if not plan.candidates else "clarify"
            elif control:
                status = "would_call"
            else:
                result = await client.post(
                    "/v1/records",
                    json={
                        "calls": [c.model_dump(mode="json", exclude_none=True) for c in plan.calls]
                    },
                )
                payloads.append(result.content)
                evidence = Evidence.model_validate_json(result.raise_for_status().content)
                status = evidence.status
                answer = baseline_answer(evidence.sources, status)
        else:
            result = await client.post("/v1/ask", json={"question": case.question})
            payloads.append(result.content)
            answer = Answer.model_validate_json(result.raise_for_status().content)
            status = answer.status
            if wire.guard and (answer.rows or answer.sources or not result.json().get("guidance")):
                issues.append("control-requires-guidance-and-no-results")
    except (httpx.HTTPError, ValidationError, ValueError) as exc:
        issues.append(type(exc).__name__)
    elapsed_ms = round(1000 * (time.perf_counter() - started), 2)
    if isinstance(case, Control):
        if status != case.status:
            issues.append("expected-" + case.status)
        if wire.hosts:
            issues.append("unsolicited-request")
    elif answer is None:
        issues.append("missing-answer")
    else:
        issues.extend(inspect_answer(case, answer))
        issues.extend(wire.verify(answer))
    if raw is not None:
        await asyncio.to_thread(
            (raw / f"{case.id}.json").write_bytes, payloads[-1] if payloads else b""
        )
    tokens = None
    if token_count:
        import tiktoken  # Optional measurement tool, never needed by the gateway.

        encoder = tiktoken.get_encoding("o200k_base")
        tokens = sum(len(encoder.encode_ordinary(b.decode())) for b in payloads)
    sources = answer.sources if answer else []
    return Receipt(
        id=case.id,
        domain=case.domain if isinstance(case, Case) else "control",
        status=status,
        issues=issues,
        hosts=list(wire.hosts),
        elapsed_ms=elapsed_ms,
        response_bytes=sum(map(len, payloads)),
        response_tokens=tokens,
        source_hits=sum(bool(s.provenance and s.provenance.cache_hit) for s in sources),
        errors=[s.error.code for s in sources if s.error],
        evidence_hash=hashlib.sha256(
            json.dumps([r.model_dump(mode="json") for r in answer.rows], sort_keys=True).encode()
        ).hexdigest()
        if answer and answer.rows
        else None,
        answer_ids=[lead[1] for row in answer.rows[: len(case.expect)] if (lead := row.primary())]
        if answer and isinstance(case, Case)
        else [],
    )


def summarize(rows: list[Receipt]) -> dict[str, int | float | None]:
    times = sorted(r.elapsed_ms for r in rows)
    return {
        "total": len(rows),
        "passed": sum(not r.issues for r in rows),
        "publisher_attempts": sum(len(r.hosts) for r in rows),
        "cache_hits": sum(r.source_hits for r in rows),
        "bad_citations": sum(x.startswith("bad-citation:") for r in rows for x in r.issues),
        "bytes": sum(r.response_bytes for r in rows),
        "tokens": sum(r.response_tokens or 0 for r in rows)
        if rows and all(r.response_tokens is not None for r in rows)
        else None,
        "median_ms": round(statistics.median(times), 2) if times else None,
        "p95_ms": times[math.ceil(len(times) * 0.95) - 1] if times else None,
    }


def report(rows: list[Receipt], warm: list[Receipt], args: argparse.Namespace) -> bool:
    cases = [r for r in rows if r.domain != "control"]
    controls = [r for r in rows if r.domain == "control"]
    successes = [r for r in cases if not r.issues]
    ok = (
        len(cases) == 100
        and len(successes) >= 90
        and len(controls) == 40
        and sum(not c.issues for c in controls) >= 38
        and not any(c.hosts for c in controls)
        and not any(i.startswith("bad-citation:") for c in rows + warm for i in c.issues)
        and not any(w.issues for w in warm)
    )
    summary = {
        "version": __version__,
        "baseline": args.baseline,
        "assessment": "bound-rows-v2",
        "passed": ok,
        "completed_at": datetime.now(UTC).isoformat(),
        "suite_sha256": hashlib.sha256(
            b"".join(
                (args.suite / f"{name}.json").read_bytes() for name in ("questions", "controls")
            )
        ).hexdigest(),
        "encoding": "o200k_base" if args.tokens else None,
        "first": summarize(cases),
        "successful": summarize(successes),
        "warm": summarize(warm),
        "controls": summarize(controls),
        "by_domain": dict(Counter(r.domain for r in successes)),
        "results": [r.model_dump() for r in rows],
        "warm_results": [r.model_dump() for r in warm],
    }
    args.output.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({k: v for k, v in summary.items() if not k.endswith("results")}))
    return ok


async def run(args: argparse.Namespace) -> bool:
    cases, controls, _ = load_suite(args.suite)
    rows: list[Receipt] = []
    warm: list[Receipt] = []
    selected = [q for q in [*cases, *controls] if not args.only or q.id in args.only]
    if args.only and {q.id for q in selected} != set(args.only):
        raise ValueError("Unknown test ID")
    if args.raw:
        await asyncio.to_thread(args.raw.mkdir, parents=True, exist_ok=True)
    async with server(args.baseline) as (client, wire):
        for case in selected:
            row = await probe(client, wire, case, args.baseline, args.tokens, args.raw)
            rows.append(row)
            print(row.id, row.status, row.issues, row.elapsed_ms, flush=True)
            if args.warm and isinstance(case, Case) and row.status == "complete" and not row.issues:
                repeat = await probe(client, wire, case, args.baseline, args.tokens, None)
                if repeat.answer_ids != row.answer_ids or repeat.evidence_hash != row.evidence_hash:
                    repeat.issues.append("inconsistent-answer")
                if repeat.hosts:
                    repeat.issues.append("warm-publisher-request")
                warm.append(repeat)
    return await asyncio.to_thread(report, rows, warm, args)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--suite", type=Path, default=Path(__file__).with_name("cases"))
    p.add_argument("--baseline", action="store_true")
    p.add_argument("--tokens", action="store_true")
    p.add_argument("--warm", action="store_true")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--only", nargs="+")
    p.add_argument("--raw", type=Path, help="Local debug output. Never publish raw publisher data.")
    raise SystemExit(0 if asyncio.run(run(p.parse_args())) else 1)
