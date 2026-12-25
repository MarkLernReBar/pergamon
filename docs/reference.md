# Pergamon reference

[Get started](../README.md#get-your-first-record) · [Browse providers](providers.md) · [Connect an agent](mcp.md) · [OpenAPI](openapi.json)

[Find a free alternative and check live coverage](free-sources.md)

## Start with a question

Use [plain-language research](questions.md) to inspect possible destinations, run follow-ups, cite individual fields and refresh a saved result. Start the local workspace with `uv run --frozen pergamon serve --ask`. The [opt-in schema](ask-openapi.json) adds the question and export endpoints. The examples below use the default gateway.

Run these commands from a checkout with uv. The first invocation installs the locked dependencies.

```sh
uv run pergamon plan EIN:13-1684331 | uv run pergamon records -
uv run pergamon research art Monet --provider artic --limit 1 | uv run pergamon records - --follow detail
uv run pergamon plan "Look up a ZIP code" --inputs '{"country":"us","postal_code":"90210"}' \
  | uv run pergamon records - | uv run pergamon records - --follow related
uv run pergamon plan https://boards.greenhouse.io/stripe | uv run pergamon records - --match-title engineer
uv run pergamon research company "Apple Inc." --preview
uv run pergamon research company "Apple Inc." --limit 2
uv run pergamon research papers 10.1038/nature12373
uv run pergamon search "Which jobs are open on a Greenhouse board?"
uv run pergamon call greenhouse jobs.list --options '{"board_token":"stripe"}' --compact
```

Each compact answer groups records under its source and keeps the citation, timestamp, license, cache state and any errors. Agents can pass a returned `detail`, `related` or `next_call` into `read_records`. Use `uv run pergamon mcp --compact` for five core tools. All existing tools remain available in the default server.

[Read the workflows](agent-workflows.md) · [New end-to-end results](expanded-workflows.json) · [Inspect live outcomes](agent-journeys.json) · [See the discovery questions and misses](discovery-evaluation.json) · [Set up the plugin](../plugins/pergamon/README.md)

## HTTP quick start

```bash
uv run --frozen pergamon serve
```

Open `http://127.0.0.1:8000/docs`, or run this request from another terminal.

```bash
curl -s http://127.0.0.1:8000/v1/scrape \
  -H 'content-type: application/json' \
  -d '{
    "provider": "crossref",
    "capability": "works.search",
    "options": {"query": "retrieval augmented generation", "limit": 3}
  }' | jq .
```

Inspect `data` for the upstream fields, `primitives` for normalized records and `provenance.source_urls` for citations. Check `page.next_cursor` before requesting another page. See [agent workflows](agent-workflows.md) for compact responses.

## API

- `GET /healthz`
- `GET /v1/providers`
- `GET /v1/providers/{provider}`
- `GET /v1/providers/{provider}/capabilities`
- `GET /v1/coverage?q=…` lists task scope, starting operations and evidence requirements
- `POST /v1/plan` with `{task, inputs?, candidates?}` prepares calls without contacting providers
- `POST /v1/research` with `{topic, query, limit?, providers?, preview?, fresh?}`
- `POST /v1/records` with `{calls, limit?, preview?}`
- `POST /v1/scrape` with `{provider, capability, options}`
- `POST /v1/providers/{provider}/execute` with `{capability, options}`

Full execution returns `data`, optional `page`, `primitives`, and `provenance`. Errors use a stable envelope with a request id, error code, retryability, and optional upstream status.

### Shared primitive model

`primitives` is the agent-friendly normalized layer. It uses 17 typed kinds (`publication`, `organization`, `person`, `job_posting`, `product`, `event`, `place`, `dataset`, `filing`, `award`, `observation`, `study`, `compound`, `taxon`, `discussion`, `document`, `entity`) while `data` retains the provider-specific payload. Adapters and manifests can map their own records. A generic entity fallback covers other responses.

- `GET /v1/primitives` — kinds and JSON Schema
- `GET /v1/primitives/coverage` — typed vs generic mapping per provider

### Discovery and batch

- `GET /v1/search?q=...` — providers, capabilities, and catalog entries
- `GET /v1/providers/search?q=...`
- `GET /v1/capabilities/search?q=...`
- `GET /v1/catalog?status=available|configurable|planned|paid_excluded&q=...`
- `GET /v1/catalog/{slug}` — one of 1,100 [source integration notes](../research/README.md), including unresolved and excluded sources
- `POST /v1/batch` — up to 20 calls with bounded concurrency and per-call errors

The catalog currently marks **133 entries available**, **57 configurable** through WordPress/Socrata/CKAN/ArcGIS/feed/OAI-PMH adapters, **806 planned**, **103 paid excluded**, and **1 non-data**. Planned entries are research candidates, not executable providers.

## Use from an MCP client

The project configuration runs five read-only tools over stdio. Try asking your agent to find a Monet painting at the Art Institute of Chicago, open its detail record and cite the museum URL. To start the same server manually from the repository root, run

```bash
uv run --frozen pergamon mcp --compact
```

Omit `--compact` for all thirteen tools, including catalog, primitive-schema, and batch operations. See [docs/mcp.md](mcp.md) for the tool list and client configuration.

## Run with Docker Compose

```bash
docker compose up --build
```

This starts Pergamon on port 8000 and Redis for shared caching. Set `PERGAMON_CONTACT_EMAIL` in your environment before using SEC EDGAR.

## Configuration

Configuration is environment-driven with the `PERGAMON_` prefix. See [.env.example](../.env.example).

| Variable | Purpose |
|---|---|
| `PERGAMON_CONTACT_EMAIL` | Identifies your deployment to upstreams; required for SEC EDGAR |
| `PERGAMON_REDIS_URL` | Optional shared cache; memory cache when unset |
| `PERGAMON_DEFAULT_CACHE_TTL_SECONDS` | Default response cache TTL |
| `PERGAMON_MAX_RESPONSE_BYTES` | Maximum upstream response size. A few large public files have their own fixed limit |
| `PERGAMON_MAX_CONCURRENCY_PER_HOST` | Per-process upstream concurrency |
| `PERGAMON_MIN_HOST_INTERVAL_SECONDS` | Minimum spacing between requests to one host |
| `PERGAMON_WORDPRESS_SITES` | JSON map of alias to WordPress base URL |
| `PERGAMON_SOCRATA_SITES` | JSON map of alias to Socrata portal |
| `PERGAMON_CKAN_SITES` | JSON map of alias to CKAN portal |
| `PERGAMON_FEED_SITES` | JSON map of alias to RSS/Atom feed URL |
| `PERGAMON_OAI_SITES` | JSON map of alias to OAI-PMH base URL |
| `PERGAMON_OPENFDA_API_KEY` | Optional openFDA key |
| `PERGAMON_CORE_API_KEY` | Optional CORE key |
| `PERGAMON_GITHUB_TOKEN` | Optional GitHub token for higher limits |
| `PERGAMON_NPS_API_KEY` | Free National Park Service key |
| `PERGAMON_COURTLISTENER_TOKEN` | Free CourtListener API token |
| `PERGAMON_OPENSTATES_API_KEY` | Free Open States API key |
| `PERGAMON_REGULATIONS_API_KEY` | Free api.data.gov key for Regulations.gov |

## Security model

Pergamon does not expose a general URL-fetching proxy. Every adapter has an explicit host allow-list, HTTPS-only URLs, public-DNS checks, redirect validation, per-host rate limiting, retries, and response size limits. Production deployments should still enforce a network egress policy to close DNS-rebinding gaps.

Public access is not an open-data license. Each adapter records the upstream license/attribution it can support; verify terms before republishing or building a mirror. Paid providers and anti-bot/paywall bypasses are out of scope.

## Development

```bash
make install
make check
make catalog
```

`make check` runs Ruff, mypy, and pytest. Offline tests include regressions and a real plugin handshake. Set `PERGAMON_CONTACT_EMAIL` for live SEC checks. `make journeys` verifies end-to-end tasks through HTTP, CLI and MCP. `uv run python scripts/benchmark.py` writes a latency/cache/singleflight/batch benchmark to `docs/benchmarks.json`. `make live-verify` runs the real end-to-end suite documented in `docs/live-verification.md`.
