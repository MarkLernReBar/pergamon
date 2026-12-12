# Pergamon TypeScript client

Typed client for Pergamon's opt-in question workflows: ask a public question,
inspect the plan before any source is contacted, re-run a saved report and
compare rows, and export a cited CSV.

The client has no runtime dependencies and uses the standard `fetch` and
`AbortController` available in Node 18.17+ and modern browsers. It does not
publish to npm from this repository; install it by path or build it locally.

## Server prerequisite

Question endpoints are opt-in. Start the server with the flag:

```sh
pergamon serve --ask            # http://127.0.0.1:8000
```

Without `--ask`, `/v1/ask` and `/v1/ask.csv` do not exist. Browser pages need
same-origin access or a proxy: the server does not enable CORS by default.

## Install and build

```sh
cd clients/typescript
npm install                     # dev dependency: typescript only
npm run build                   # emits dist/
npm test                        # builds, then runs the socket-level tests
```

Consume it from another project in this repo:

```sh
npm install /path/to/pergamon/clients/typescript
```

## Ask, preview, refresh, CSV

```ts
import {
  PergamonClient,
  PergamonCsvError,
  PergamonHttpError,
  PergamonTimeoutError,
} from "pergamon-client";

const client = new PergamonClient({
  baseUrl: "http://127.0.0.1:8000",
  timeoutMs: 60_000,
});

const question = "Which organization has EIN 13-1684331?";

// Offline: shows the intended calls. No source is contacted.
const plan = await client.preview(question, { limit: 1, max_calls: 2 });
console.log(plan.status); // "preview"
console.log(plan.calls);

// Live: cited rows. `max_calls` is a hard budget; `limit` bounds the window.
const report = await client.ask(question, { limit: 1, max_calls: 2 });
for (const row of report.rows) {
  console.log(row.key, row.fields.title?.value);
  console.log(row.gaps);       // fields we could not establish, with reasons
  console.log(row.conflicts);  // competing values, each with its citation
  console.log(row.links);      // identity decisions between records
}

// Re-run against a fresh fetch and compare with the stored snapshot.
const refreshed = await client.refresh(report);
const changes = client.changes(refreshed); // Changes | null
if (changes) {
  console.log(changes.added, changes.changed, changes.removed, changes.unchanged);
}

// Cited CSV. The server answers JSON for every report without rows.
try {
  const csv = await client.csv(question, { limit: 1, max_calls: 2 });
  console.log(csv);
} catch (error) {
  if (error instanceof PergamonCsvError) {
    console.log(error.status, error.report?.guidance);
  }
}
```

`ask` also accepts `previous: report.snapshot` directly and `fresh: true` to
bypass the result cache. A snapshot is tied to the question, `limit` and
`max_calls` that produced it; the server rejects a mismatched one, and
`refresh` reuses them from `report.recipe`. A `signal` aborts the request and
rejects with the signal's reason.

## Report shape

Field names mirror the JSON API, so a report can be stored and replayed
without translation. The parts that matter for review:

- `status`: `complete`, `partial`, `failed`, `empty`, `clarify`, `unsupported`,
  or `preview`. `complete` and `partial` are the only statuses with rows.
- `rows[].fields[name]`: a `Fact` with `value`, `source` (index into
  `report.sources`), `record_id`, `path`, and `confidence`.
- `sources[].provenance.source_urls`: the exact upstream URLs behind each fact,
  with `fetched_at`, `upstream_status`, attribution and license.
- `coverage`: scope, whether the window was exhaustive, and per-step
  `investigations` with `considered`/`checked`/`verified` counts.
- `snapshot`: opaque row fingerprints used by `refresh`; `changes` reports
  added, changed, removed, unobserved and unchanged rows.


`parseReport(value)` and `parseSnapshot(value)` validate a stored report or
snapshot before reuse, for example when loading one from disk. Validation
resolves every cited `path` in the record it names and compares the value, so
a report whose fact disagrees with its source, cites a record from a failed or
empty source, or links one record to itself is rejected.

## Errors

All errors extend `PergamonError` and carry a stable `code`:

| Class | When |
| --- | --- |
| `PergamonInputError` | Local argument rejected before a request is sent |
| `PergamonNetworkError` | No response (connection, DNS, TLS, socket) |
| `PergamonTimeoutError` | The client's `timeoutMs` elapsed |
| `PergamonAbortError` | The caller's `AbortSignal` fired without a reason |
| `PergamonHttpError` | Non-2xx response; carries `status`, server `code`, `requestId`, `retryable`, `retryAfterSeconds`, `details` |
| `PergamonResponseError` | 2xx body was not JSON or did not match the contract |
| `PergamonCsvError` | `/v1/ask.csv` answered with JSON; carries `status` and the parsed `report` when available |

## Verifying against a real server

`test/live.mjs` starts a transient loopback `pergamon serve --ask` from this
checkout, asks a real question, fetches a cited URL, previews, refreshes,
exports CSV, and checks an honest offline response:

```sh
PERGAMON_PYTHON=/path/to/.venv/bin/python node test/live.mjs
```

Point it at an already running server with `PERGAMON_URL=http://127.0.0.1:8000`.
