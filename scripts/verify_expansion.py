"""Check the 0.2 additions without hitting unrelated sources or shared demo keys."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
from live_verify import Case, LiveContext, _free_port, _wait_for_health, expansion_cases, save_case

from pergamon.contracts import ExecuteResponse
from pergamon.research import Evidence


async def qualify(client: httpx.AsyncClient) -> list[dict[str, object]]:
    ctx = LiveContext(client)

    async def check(case: Case) -> dict[str, object]:
        label = f"{case.provider}:{case.capability}"
        body = await ctx.call(case.provider, case.capability, case.options)
        result = ExecuteResponse.model_validate(body)
        rows = result.primitives
        assert all(
            r.provider == case.provider
            and r.id
            and r.title
            and not r.title.startswith(f"{case.provider} {case.capability} record ")
            and not r.id.endswith(":unknown")
            for r in rows
        ), label
        assert len({r.id for r in rows}) == len(rows), label
        assert result.provenance.license and result.provenance.attribution, label
        data = result.data
        if label == "bls:series.observations":
            assert data["count"] == len(data["series"])
            assert data["total_observations"] == len(rows)
            assert [(r.metric, r.value) for r in rows] == [
                (series["series_id"], o["value"])
                for series in data["series"]
                for o in series["observations"]
            ]
        elif isinstance(data, dict) and isinstance(data.get("count"), int):
            assert data["count"] == len(rows), (label, data["count"], len(rows))
        if label == "cfpb-complaints:complaints.aggregate":
            assert [(r.title, r.value) for r in rows] == [
                (b["key"], b["count"]) for b in data["buckets"]
            ]
        if label == "fdic-banks:locations.search":
            assert all(
                b["address"] in p.address and b["office_id"] == p.identifiers["office_id"]
                for b, p in zip(data["locations"], rows, strict=True)
            )
        if label == "fdic-banks:financials.get":
            assert len(rows) == 5 and all(r.value == data["financials"][r.metric] for r in rows)
        if label == "frankfurter:currencies.list":
            assert {r.identifiers["currency"]: r.name for r in rows} == data["currencies"]
        if label == "eonet:categories.list":
            assert [r.identifiers["category"] for r in rows] == [
                c["id"] for c in data["categories"]
            ]
        if case.provider == "huggingface":
            assert all("whisper" in r.title.lower() and r.url.endswith(r.title) for r in rows)
        key = json.dumps(
            {"provider": case.provider, "capability": case.capability, "options": case.options},
            sort_keys=True,
            separators=(",", ":"),
        )
        full, compact = ctx.sizes[key]
        receipt = {
            "provider": case.provider,
            "capability": case.capability,
            "status": "passed",
            "plan_and_compact": True,
            "primitives": len(rows),
            "first_record_id": rows[0].id,
            "first_title": rows[0].title[:140],
            "source_urls": result.provenance.source_urls,
            "raw_bytes": full,
            "first_three_bytes": compact,
        }
        print("PASS", label, len(rows), rows[0].id, flush=True)
        return receipt

    families: dict[str, list[Case]] = {}
    for case in expansion_cases():
        families.setdefault(case.provider, []).append(case)
    slots = asyncio.Semaphore(4)
    checkpoint = Path(".live/expansion.jsonl")
    checkpoint.parent.mkdir(exist_ok=True)  # noqa: ASYNC240
    checkpoint.write_text("")  # noqa: ASYNC240

    async def family(group: list[Case]) -> list[dict[str, object]]:
        async with slots:
            results = []
            for case in group:
                try:
                    result = await check(case)
                except Exception as exc:
                    result = {
                        "provider": case.provider,
                        "capability": case.capability,
                        "status": "failed",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                    print("FAIL", result, flush=True)
                save_case(checkpoint, result)
                results.append(result)
            return results

    results = await asyncio.gather(*(family(group) for group in families.values()))
    return [row for group in results for row in group]


async def main() -> None:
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
        "--timeout-graceful-shutdown",
        "4",
        "--log-level",
        "warning",
        env={**os.environ, "PERGAMON_REDIS_URL": "", "PERGAMON_DEFAULT_CACHE_TTL_SECONDS": "300"},
    )
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=210) as client:
            await _wait_for_health(client, "/healthz")
            receipts = await qualify(client)
            response = await client.post(
                "/v1/records",
                json={
                    "calls": [
                        {
                            "provider": "fdic-banks",
                            "capability": "institutions.search",
                            "options": {"name": "ZzxxyyNoSuchBankClaimTest", "limit": 2},
                        }
                    ]
                },
            )
            empty = Evidence.model_validate(response.json())
            assert (
                empty.status == "empty" and empty.record_count == 0 and empty.sources[0].provenance
            )
    finally:
        server.terminate()
        await asyncio.wait_for(server.wait(), timeout=10)
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "providers": len({r["provider"] for r in receipts}),
        "capabilities": len(receipts),
        "passed": sum(r["status"] == "passed" for r in receipts),
        "failed": sum(r["status"] == "failed" for r in receipts),
        "empty_bank": empty.status,
        "results": receipts,
    }
    Path("docs/source-expansion.json").write_text(  # noqa: ASYNC240
        json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    )
    if report["failed"]:
        raise SystemExit(f"{report['failed']} live cases failed. See docs/source-expansion.json")
    print("PASS", report["providers"], "providers", len(receipts), "capabilities and empty bank")


if __name__ == "__main__":
    asyncio.run(main())
