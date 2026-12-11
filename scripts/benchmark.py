from __future__ import annotations

import asyncio
import json
import statistics
import time
from pathlib import Path
from typing import Any

import httpx

from pergamon.app import create_app
from pergamon.config import Settings


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, round((len(ordered) - 1) * pct))
    return ordered[index]


async def main() -> None:
    settings = Settings(min_host_interval_seconds=0, default_cache_ttl_seconds=300)
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.002)
        return httpx.Response(200, json={"message": {"items": [], "total-results": 0}})

    app = create_app(
        settings,
        http_transport=httpx.MockTransport(handler),
        resolve_dns=False,
    )
    transport = httpx.ASGITransport(app=app)
    results: dict[str, Any] = {}

    async with httpx.AsyncClient(
        transport=transport, base_url="http://benchmark", timeout=30
    ) as client:
        cold_latencies: list[float] = []
        for index in range(50):
            start = time.perf_counter()
            response = await client.post(
                "/v1/scrape",
                json={
                    "provider": "crossref",
                    "capability": "works.search",
                    "options": {"query": f"cold-{index}", "limit": 1},
                },
            )
            assert response.status_code == 200
            cold_latencies.append((time.perf_counter() - start) * 1000)

        await client.post(
            "/v1/scrape",
            json={
                "provider": "crossref",
                "capability": "works.search",
                "options": {"query": "warm", "limit": 1},
            },
        )
        warm_latencies: list[float] = []
        for _ in range(100):
            start = time.perf_counter()
            response = await client.post(
                "/v1/scrape",
                json={
                    "provider": "crossref",
                    "capability": "works.search",
                    "options": {"query": "warm", "limit": 1},
                },
            )
            assert response.status_code == 200
            assert response.json()["provenance"]["cache_hit"] is True
            warm_latencies.append((time.perf_counter() - start) * 1000)

        calls = 0
        start = time.perf_counter()
        responses = await asyncio.gather(
            *(
                client.post(
                    "/v1/scrape",
                    json={
                        "provider": "crossref",
                        "capability": "works.search",
                        "options": {"query": "singleflight", "limit": 1},
                    },
                )
                for _ in range(25)
            )
        )
        singleflight_elapsed = (time.perf_counter() - start) * 1000
        singleflight_calls = calls
        assert all(response.status_code == 200 for response in responses)

        discovery_latencies: list[float] = []
        for _ in range(100):
            start = time.perf_counter()
            response = await client.get("/v1/search?q=crossref")
            assert response.status_code == 200
            discovery_latencies.append((time.perf_counter() - start) * 1000)

        catalog_latencies: list[float] = []
        for _ in range(100):
            start = time.perf_counter()
            response = await client.get("/v1/catalog?q=crossref")
            assert response.status_code == 200
            catalog_latencies.append((time.perf_counter() - start) * 1000)

        batch_calls = [
            {
                "provider": "crossref",
                "capability": "works.search",
                "options": {"query": f"batch-{index}", "limit": 1},
            }
            for index in range(20)
        ]
        start = time.perf_counter()
        batch = await client.post("/v1/batch", json={"calls": batch_calls})
        batch_elapsed = (time.perf_counter() - start) * 1000
        assert batch.status_code == 200
        assert all(item["success"] for item in batch.json()["items"])

    results["cold_unique_requests"] = {
        "requests": len(cold_latencies),
        "p50_ms": round(statistics.median(cold_latencies), 3),
        "p95_ms": round(percentile(cold_latencies, 0.95), 3),
        "mean_ms": round(statistics.mean(cold_latencies), 3),
    }
    results["warm_cache_hits"] = {
        "requests": len(warm_latencies),
        "p50_ms": round(statistics.median(warm_latencies), 3),
        "p95_ms": round(percentile(warm_latencies, 0.95), 3),
        "mean_ms": round(statistics.mean(warm_latencies), 3),
    }
    results["singleflight"] = {
        "concurrent_requests": 25,
        "upstream_calls": singleflight_calls,
        "elapsed_ms": round(singleflight_elapsed, 3),
    }
    results["discovery"] = {
        "requests": len(discovery_latencies),
        "p50_ms": round(statistics.median(discovery_latencies), 3),
        "p95_ms": round(percentile(discovery_latencies, 0.95), 3),
        "mean_ms": round(statistics.mean(discovery_latencies), 3),
    }
    results["catalog"] = {
        "requests": len(catalog_latencies),
        "p50_ms": round(statistics.median(catalog_latencies), 3),
        "p95_ms": round(percentile(catalog_latencies, 0.95), 3),
        "mean_ms": round(statistics.mean(catalog_latencies), 3),
    }
    results["batch"] = {
        "calls": len(batch_calls),
        "elapsed_ms": round(batch_elapsed, 3),
        "all_succeeded": True,
    }

    output = Path("docs/benchmarks.json")
    output.write_text(json.dumps(results, indent=2) + "\n")  # noqa: ASYNC240
    print(json.dumps(results, indent=2))
    await app.state.http.close()
    await app.state.cache.close()


if __name__ == "__main__":
    asyncio.run(main())
