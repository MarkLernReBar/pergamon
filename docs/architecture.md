# Pergamon architecture

Pergamon is a self-hosted source gateway. It gives applications one typed HTTP contract while keeping each upstream's identity, source URL, license, and failure mode visible.

## Verification

The repository has three complementary test surfaces:

- `make check`: fast unit/contract tests with mocked HTTP transports, Ruff, and mypy.
- `make live-verify`: a real uvicorn server and real upstream HTTP calls for every keyless capability, with schema/provenance/primitive assertions, cache and batch checks, and MCP stdio. Results are in `docs/live-verification.md`.

- `make journeys` tests discovery, identity checks, exact identifiers, follow-up calls, pagination, compact MCP and CLI behavior on actual providers.

## Agent requests

`POST /v1/plan` matches references or ranks registered operations, then shares local validation with `/v1/records`. It returns executable calls separately from candidates that require input. Only running selected calls sends data to a provider.

`POST /v1/research` builds an inspectable list of typed calls. `POST /v1/records` accepts those calls directly. Both use the existing gateway and its cache. A compact projection is built after retrieval so a reduced display never replaces a cached full result. The CLI and MCP server use the same research service. [Behavior and evidence](agent-workflows.md)

## Shared primitives

Full execution has two layers.

- `data`: the provider-specific payload, preserved for fidelity;
- `primitives`: a normalized list using 17 typed kinds (`publication`, `organization`, `person`, `job_posting`, `product`, `event`, `place`, `dataset`, `filing`, `award`, `observation`, `study`, `compound`, `taxon`, `discussion`, `document`, `entity`).

Typed mappers cover the hand-written adapters. Declarative manifests can map records to primitives without Python code. A generic entity fallback keeps unmapped records usable without pretending they have a specialized type. `GET /v1/primitives` exposes the JSON Schema and `GET /v1/primitives/coverage` reports typed versus generic coverage.

## Request path

1. A client calls `POST /v1/scrape` or `POST /v1/providers/{provider}/execute`.
2. The provider registry resolves the adapter and capability.
3. The gateway validates `options` against the capability's Pydantic input model.
4. A deterministic cache key is derived from provider, capability, and options.
5. The adapter calls its allow-listed upstream through `HttpGateway`.
6. The adapter returns normalized `data`, optional `page`, and provenance.
7. The gateway wraps the result in `ExecuteResponse` and caches it for the resolved TTL.

There is deliberately no route that accepts an arbitrary upstream URL. `POST /v1/batch` runs up to 20 read-only calls with bounded concurrency and per-call errors. `GET /v1/search`, `/v1/providers/search`, and `/v1/capabilities/search` provide discovery over the executable registry and the 1,100-entry catalog. The MCP server in `src/pergamon/mcp_server.py` exposes the same registry and gateway through `list_providers`, `get_provider`, and `execute`; it does not add a second execution path or an arbitrary URL tool.

## Contracts

- `ExecuteRequest`: provider, capability, options, optional cache TTL.
- `ExecuteResponse`: `success`, provider, capability, `data`, `page`, and `provenance`.
- `AdapterResult`: the adapter-owned part of the response.
- `CapabilityDescriptor`: capability id, summary, and input model.
- `ProviderDescriptor`: provider metadata and capability list.

`data` is constrained to JSON values. Provider payloads are not typed as `Any` at the API boundary. Provider-specific input models reject invalid values before an upstream request is made.

## HTTP safety

`HttpGateway` enforces:

- HTTPS only, no URL credentials, default port only;
- exact or wildcard host allow-list per adapter;
- DNS resolution to public IP addresses, with a five-minute DNS cache;
- allow-list validation on every redirect;
- per-host concurrency and minimum request spacing;
- retries for transient GET/HEAD failures with bounded `Retry-After`;
- response byte limits, checked against both `Content-Length` and streamed bytes;
- no Brotli advertisement unless the runtime can decode it.

The DNS check is defense in depth, not a complete egress boundary. A production deployment should also use a network egress policy or proxy that prevents access to private and link-local networks. This closes the DNS-rebinding gap between validation and connection.

## Declarative providers

`src/pergamon/manifests/*.json` defines providers without Python code. Generic adapters also cover configured WordPress, Socrata, CKAN, RSS/Atom, OAI-PMH, and ArcGIS sources: input JSON Schema, request path/query/body templates, response projections, pagination paths, optional auth, cache TTL, timeout, and primitive mapping. `src/pergamon/manifest.py` validates the manifest, generates a Pydantic input model, executes the request, and maps primitives. This is the path for adding many similar REST providers safely; complex HTML or multi-step sources still get a hand-written adapter.

## Cache

- Default: in-process memory cache.
- Optional: Redis via `PERGAMON_REDIS_URL`.
- Cache key: SHA-256 of canonical provider, capability, and options JSON.
- TTL: request override, then adapter suggestion, then `PERGAMON_DEFAULT_CACHE_TTL_SECONDS`, capped by `PERGAMON_MAX_CACHE_TTL_SECONDS`.
- `cache_ttl_seconds: 0` reads the source and keeps no answer. If that read was whole, an older kept answer for the same call is dropped.
- An answer from a read that began earlier never replaces what a later read of the same call settled. The memory cache orders the reads of its process. In Redis the order holds for all processes: each settled call leaves a mark `pergamon:cache:began:{...}` for 15 minutes, also with `cache_ttl_seconds: 0`, with the time of the Redis server at which its read began. The kept answers have the same form as before. An older version ignores the marks, so it can still store an older answer while both versions run. If the Redis server cannot tell the time, or its user may not run `WATCH`, `MULTI` and `EXEC`, the last write wins. If the clock of the server steps back, as after a failover, a newer read can neither replace nor drop an older answer until the clock has caught up or the mark is gone, so for 15 minutes at most. The mark outlasts the longest limit of a read, which is 10 minutes.
- Cache failures are surfaced as `cache_unavailable`; they are not silently treated as an empty cache.

- A partial answer is never kept, whatever lifetime the caller asks for. `partial` or `provenance.failed_reads` marks it, so the same call can complete it once the source is back. `provenance.retry_helps` is false when it cannot, such as after a 401 or 403 to a call with a key.
- A file that an adapter holds in memory with one part missing is kept for 5 minutes at most. Every answer from it is marked, and until then the same call sends no new request.
- An answer that needed no publisher request has the time of an earlier read in `fetched_at`.
- A caller without a lifetime never gets an answer older than the source suggests.
- Identical calls that wait together share one read. Each gets its own copy of the answer, also when a part is missing, or the same error. A later call asks again. A call with `cache_ttl_seconds: 0` always makes its own read. A cancelled caller ends only its own wait.

A cache hit keeps the original `fetched_at` and source URLs and sets `provenance.cache_hit = true`.

## Errors

Errors use a stable envelope:

```json
{
  "success": false,
  "error": {
    "code": "invalid_options",
    "message": "Invalid capability options",
    "retryable": false,
    "upstream_status": null,
    "details": {"errors": []}
  },
  "request_id": "..."
}
```

Provider 404s, invalid options, missing provider configuration, upstream failures, upstream rate limits, oversized responses, and cache failures are distinct. Upstream error bodies are not leaked by default.

## Scaling

The process is stateless except for its cache. Run multiple replicas behind a load balancer and use Redis for shared caching. Concurrent cache misses for the same provider/capability/options are coalesced with per-key singleflight; the benchmark in `docs/benchmarks.json` shows 25 concurrent identical requests producing one upstream call. Upstream politeness is per process, so production deployments that need a strict global rate should put a shared rate limiter or egress queue in front of the adapters.

Bulk ingestion is a separate concern. A provider that publishes open snapshots should get an ingestion job and local index rather than high-volume live API calls. The current repository implements live adapters; it does not pretend a live adapter is a data mirror. A few adapters read one whole public file, such as the daily SAM.gov extract, and keep it in process memory for up to a day. Each process holds its own copy, so count that memory when you run several replicas.
