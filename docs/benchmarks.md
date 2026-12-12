# Benchmarks

The [live benchmark](reliability.md#load-and-payload-size) starts a real server, checks answers from five publishers, runs a concurrent cold request and measures a minute of cache traffic. [Download the measurements](live-benchmark.json).

## Earlier isolated measurements

`scripts/benchmark.py` measures the gateway with a mocked upstream so the numbers isolate Pergamon's overhead rather than internet variance.

```bash
uv run python scripts/benchmark.py
```

Latest local run (Apple Silicon, Python 3.14, mocked 2 ms upstream):

| Scenario | Requests | p50 | p95 | Mean |
|---|---:|---:|---:|---:|
| Cold unique requests | 50 | 3.5 ms | 4.0 ms | 3.7 ms |
| Warm cache hits | 100 | 0.9 ms | 1.1 ms | 0.9 ms |
| Discovery `/v1/search` | 100 | 1.9 ms | 2.6 ms | 2.0 ms |
| Catalog search `/v1/catalog` | 100 | 1.2 ms | 1.3 ms | 1.2 ms |

Additional checks from the same run:

- **Singleflight:** 25 concurrent identical cache misses produced **1 upstream call** in **13.4 ms**.
- **Batch:** 20 calls completed in **13.9 ms** with bounded concurrency.

The raw numbers are in [benchmarks.json](benchmarks.json). Re-run after changing the gateway, cache, or HTTP path. Treat these as local regression measurements, not a production capacity claim.
