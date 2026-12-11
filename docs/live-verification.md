# Live verification

Generated: 2026-12-11T22:56:08Z. This run used a real uvicorn server on localhost and real upstream HTTP requests. No mocked transports.

## Full run

- **197 live capability cases passed** across **102 providers** and **195 unique capabilities** (extra cases cover all configured feed aliases).
- **3 failures** after retries.
- **2 credential-gated capabilities** could not be exercised because no credential was available. The real `provider_not_configured` boundary was verified.
- NPS and Regulations.gov can use a shared public demo key. Rate limits are failures.
- Cache behavior, batch ordering/partial errors, and the MCP stdio surface were also exercised against the live server.
- Checks include HTTP 200, non-empty data, source URLs (except local feed listing), upstream 2xx status, and at least one schema-valid primitive.

The full machine-readable evidence is in [live-verification.json](live-verification.json).

## Focused runs

The [source expansion](source-expansion.json) has its own dated results for every new operation. It rejects generic placeholder titles, compares counts and checks individual values for bank branches, financial measures, complaint buckets, BLS series, event categories and currency codes. It also tests an unmatched bank search.

The [workflow checks](expanded-workflows.json) record CLI and MCP evidence, including the elevation comparison on a fresh server. These are separate runs. The full run retains its original failures below.

## Credential-gated capabilities

| Provider | Capability | Required environment variable |
|---|---|---|
| courtlistener | `opinions.search` | `PERGAMON_COURTLISTENER_TOKEN` |
| openstates | `bills.search` | `PERGAMON_OPENSTATES_API_KEY` |

## Failed calls

- opentopodata/elevation.get — opentopodata/elevation.get: stale or unsafe provenance
- nps/parks.search — nps/parks.search HTTP 429. Retry-After 3836
- nps/alerts.list — Skipped after nps HTTP 429. Retry-After 3836

## Slow cases (>= 2s)

| Provider | Capability | Latency |
|---|---|---:|
| arcgis | `layers.query` | 60836 ms |
| gutendex | `books.search` | 50833 ms |
| spaceflightnews | `blogs.search` | 14447 ms |
| europepmc | `articles.get` | 12630 ms |
| europepmc | `articles.search` | 8516 ms |
| wheretheiss | `satellites.get` | 6678 ms |
| openfoodfacts | `products.search` | 4597 ms |
| loc | `items.get` | 4138 ms |
| eonet | `categories.list` | 3041 ms |
| alphafold | `predictions.get` | 2156 ms |
| spaceflightnews | `articles.search` | 2129 ms |

## Reproduce

```bash
uv run python scripts/live_verify.py
uv run python scripts/verify_expansion.py
uv run python scripts/verify_workflows.py
```

Set `PERGAMON_CONTACT_EMAIL` first. The server uses an isolated memory cache. Each case checks the cold response, prepares a plan and compares the first three records against the very same data. Combined latency includes both calls. Sizes are decompressed JSON.

## Client plugin validation

`claude plugin validate plugins/pergamon` passes, including the MCP server, commands, agent, icon, and declared network hosts. Run `make journeys` to exercise the plugin launcher over stdio. An authenticated Claude chat is outside that test.
