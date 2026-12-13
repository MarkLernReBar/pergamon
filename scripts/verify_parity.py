"""Run live publisher or adapter cases through a clean server, without storing row contents."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

import httpx
from live_verify import (
    Case,
    LiveContext,
    _free_port,
    _wait_for_health,
    expansion_cases,
    portal_cases,
)
from pydantic import JsonValue

from pergamon.contracts import ExecuteResponse
from pergamon.primitive_utils import primitive_id


def check_record_counts(result: ExecuteResponse) -> None:
    data = result.data
    if not isinstance(data, dict) or "count" not in data:
        return
    if (result.provider, result.capability) == ("odh-stays", "operating_seasons.search"):
        # The page counts places. Each operating period produces a separate event.
        places = data["seasons"]
        assert isinstance(places, list) and data["count"] == len(places)
        expected = []
        for place in places:
            assert isinstance(place, dict) and place["id"]
            periods = place["schedules"]
            assert isinstance(periods, list) and periods
            for period in periods:
                assert isinstance(period, dict)
                expected.append(primitive_id(
                    "odh-stays", "season", place["id"], period["start"], period["stop"]
                ))
        assert [(row.kind, row.id) for row in result.primitives] == [
            ("event", identifier) for identifier in expected
        ]
    elif result.provider != "bls":
        assert data["count"] == len(result.primitives)


async def exercise(case: Case, ctx: LiveContext) -> dict[str, JsonValue]:
    body = await ctx.call(case.provider, case.capability, case.options)
    result = ExecuteResponse.model_validate(body)
    rows = result.primitives
    p = result.provenance
    assert p.attribution and p.license
    assert len({r.id for r in rows}) == len(rows)
    for row in rows:
        assert (
            row.provider == case.provider and row.title.strip() and not row.id.endswith(":unknown")
        )
    if case.provider.startswith("portal-"):
        assert len(rows) <= int(str(case.options["limit"]))
        assert all(r.url and r.url.startswith(("https://", "http://")) for r in rows)
        if case.capability == "datasets.search":
            assert all(r.kind == "dataset" and r.identifiers["dataset_id"] for r in rows)
        else:
            assert all(
                r.attributes["columns"]
                and r.identifiers["dataset_id"] == case.options["dataset_id"]
                for r in rows
            )
    check_record_counts(result)
    return {
        "fetched_at": p.fetched_at.isoformat(),
        "http": p.upstream_status,
        "records": len(rows),
        "url": p.source_urls[0],
        "first_id_sha256": hashlib.sha256(rows[0].id.encode()).hexdigest(),
    }


async def verify(client: httpx.AsyncClient, cases: list[Case], output: Path) -> None:
    slots = asyncio.Semaphore(12)
    groups: dict[str, list[Case]] = defaultdict(list)
    for c in cases:
        if c not in groups[c.provider]:
            groups[c.provider].append(c)
    results: list[dict[str, JsonValue]] = []

    async def run(group: list[Case]) -> None:
        async with slots:
            ctx = LiveContext(client)
            for i, c in enumerate(group):
                if i and c.provider == "gdelt":
                    await asyncio.sleep(6)
                receipt: dict[str, JsonValue] = {
                    "provider": c.provider,
                    "capability": c.capability,
                    "options": c.options,
                }
                try:
                    receipt.update(await asyncio.wait_for(exercise(c, ctx), 60))
                except Exception as exc:
                    receipt["failure"] = f"{type(exc).__name__} {exc}"[:240]
                    print("FAIL", receipt, flush=True)
                results.append(receipt)
                with output.open("a") as f:
                    f.write(json.dumps(receipt, ensure_ascii=False) + "\n")
                if len(results) % 100 == 0:
                    print(len(results), "of", len(cases), flush=True)

    await asyncio.gather(*(run(group) for group in groups.values()))
    failures = sum("failure" in r for r in results)
    print(f"{len(results) - failures} passed, {failures} failed")
    if failures:
        raise SystemExit(1)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", choices=["portals", "adapters", "alternatives"])
    parser.add_argument("--provider", action="append")
    args = parser.parse_args()
    if args.group == "portals":
        cases = portal_cases()
    elif args.group == "adapters":
        batches = {
            "accounts",
            "audience",
            "charities",
            "charters",
            "civic",
            "commerce",
            "entertainment",
            "licenses",
            "markets",
            "news",
            "science",
            "signals",
            "transit",
        }
        cases = expansion_cases(batches)
    else:
        from pergamon.alternatives import routes

        cases = [Case(r.provider, r.capability, r.example) for r in routes()]
    if args.provider:
        cases = [c for c in cases if c.provider in args.provider]
    if not cases:
        raise SystemExit("No matching cases")
    from datetime import UTC, datetime

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
    path = Path(".live") / f"{args.group}-{stamp}.jsonl"
    print(f"Saving {len(cases)} cases to {path}", flush=True)
    path.parent.mkdir(exist_ok=True)
    path.write_text("")
    port = _free_port()
    server = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "uvicorn",
        "pergamon.app:create_app",
        "--factory",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "warning",
        env={**os.environ, "PERGAMON_REDIS_URL": "", "PERGAMON_DEFAULT_CACHE_TTL_SECONDS": "300"},
    )
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=65) as client:
            await _wait_for_health(client, "/healthz")
            await verify(client, cases, path)
    finally:
        server.terminate()
        await asyncio.wait_for(server.wait(), timeout=30)


if __name__ == "__main__":
    asyncio.run(main())
