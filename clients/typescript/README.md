# Pergamon TypeScript client

Ask a public question from TypeScript,
inspect the plan before any source is contacted, re-run a saved report and
compare rows, and export a cited CSV.

The client has no runtime dependencies and uses the standard `fetch` and
`AbortController` available in Node 18.17+ and modern browsers. It is not
published to a registry from this repository. Install it from a packed
tarball, from this git repository's `clients/typescript` subfolder, or by
building it locally.

## Server prerequisite

Start the default server with `pergamon serve` for named workflows. To also enable plain-language questions, use this command.

```sh
pergamon serve --ask            # http://127.0.0.1:8000
```

Without `--ask`, `/v1/ask`, `/v1/ask.csv` and `/v1/ask/export` do not exist.
Named workflows (`/v1/workflows`, `/v1/workflows/run`, `/v1/workflows/export`)
are part of the default gateway and need no flag.
Browser pages need same-origin access or a proxy because the server
leaves CORS disabled by default.

## Install and build

```sh
cd clients/typescript
npm install                     # dev dependency: typescript only
npm run build                   # emits dist/
npm test                        # builds, then runs the socket-level tests
```

### Install the packed tarball (no local build)

`npm pack` runs the `prepare` build first, so the tarball ships compiled
`dist/` files and a consumer needs neither TypeScript nor a build step:

```sh
cd clients/typescript
npm pack                        # pergamon-client-0.2.0.tgz

mkdir /tmp/pergamon-smoke && cd /tmp/pergamon-smoke
npm init -y
npm install /path/to/pergamon/clients/typescript/pergamon-client-0.2.0.tgz
cp /path/to/pergamon/clients/typescript/example/pack-consumer.mjs .
PERGAMON_URL=http://127.0.0.1:8000 node pack-consumer.mjs
```

`example/pack-consumer.mjs` is the packaged consumption example: it imports
the installed `pergamon-client`, lists the server's workflow directory, runs
the real `erate` and `prospect` workflows in preview, and checks that every
input the client refuses locally (reversed dates, `funding_year` below 2016,
`page` above 10000, `end_date` `9999-12-31`; a prospect anchor outside company
mode, a date window outside the event modes, an incomplete window, a
non-Chicago location) is refused by the running server too, with 422
`invalid_request`. It exits 0 only when all of that passes against the
tarball-installed package.

### Install from this git repository

The package lives in the `clients/typescript` subfolder of
[MarkLernReBar/pergamon](https://github.com/MarkLernReBar/pergamon). npm
cannot install a git subdirectory — it either fails on the missing root
`package.json` or, when a root manifest exists, silently installs the wrong
(root) package — so use a package manager that supports subfolder git
dependencies, or a plain clone:

```sh
# pnpm reads the #path: selector. pnpm 10 refuses to run the git dep's
# prepare build until the exact resolved specifier is allowlisted in
# pnpm-workspace.yaml — pnpm's own error message names the line to add:
#
#   onlyBuiltDependencies:
#     - "pergamon-client@github:MarkLernReBar/pergamon#<commit>&path:clients/typescript"
pnpm add "github:MarkLernReBar/pergamon#path:clients/typescript"

# or clone and install the subfolder with npm:
git clone https://github.com/MarkLernReBar/pergamon
cd pergamon/clients/typescript && npm install && npm run build
```

The package's `prepare` script runs `npm run build`, so installs that
execute lifecycle scripts (a plain clone with npm, pnpm 9 and below)
produce `dist/` without extra steps. bun and npm do not resolve the
`#path:` subfolder selector; for those, use the tarball or a clone.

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
console.log(plan.coverage.possible_providers); // Includes conditional calls and fallbacks
console.log(plan.calls); // Starting calls only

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
  } else {
    throw error;
  }
}

// Export the evidence in a report you already read. The report is validated
// and sent to the server for conversion. Publishers receive no new requests.
try {
  const saved = await client.exportCsv(report);
  console.log(saved);
} catch (error) {
  if (error instanceof PergamonCsvError) {
    console.log(error.status, error.report?.status); // the report had no rows
  } else {
    throw error;
  }
}
```

`exportCsv(report)` validates the saved report with `parseReport` and posts
it to `/v1/ask/export`. The server checks each field against the evidence
in the supplied JSON. This preserves the original retrieval times.
For fresh results, use `csv(question)`.

A field that disagrees with its source record raises `PergamonInputError`
before any request. These checks establish consistency within the report.
They cannot authenticate a file supplied by someone else. A report with no
rows raises `PergamonCsvError` with the report and status attached.

`ask` also accepts `previous: report.snapshot` directly and `fresh: true` to
bypass the result cache. A snapshot is tied to the question, `limit` and
`max_calls` that produced it; the server rejects a mismatched one, and
`refresh` reuses them from `report.recipe`. A `signal` aborts the request and
rejects with the signal's reason.

## Named workflows

A named workflow is a typed recipe with explicit inputs, so no question has to
be interpreted. `listWorkflows()` returns each recipe's `id`, `scope`,
`limitations`, a JSON Schema for its `inputs`, and a valid `example`.

```ts
import { PergamonClient, PergamonWorkflowCsvError } from "pergamon-client";

const client = new PergamonClient();
const recipes = await client.listWorkflows();

// Plan offline: status "preview", typed starting calls, no sources or rows.
const plan = await client.runWorkflow({
  workflow: "paper",
  inputs: { doi: "10.1038/nature12373" },
  preview: true,
});

const report = await client.runWorkflow({
  workflow: "paper",
  inputs: { doi: "10.1038/nature12373" },
  limit: 5,
});

const next = await client.refreshWorkflow(report); // fresh fetch, adds `changes`
const csv = await client.workflowCsv(report);      // saved evidence, no second fetch
```

`workflow` is one of `company`, `market`, `hiring`, `spending`, `financials`,
`paper`, `licenses`, `monitor`, `growth-signals`, `counterparty-risk`,
`property-risk`, `erate` or `prospect`, and TypeScript narrows `inputs` to
match it.
A request is validated before sending: an unknown workflow, an unknown input,
a malformed identifier, an impossible date window or a `limit` outside 1..20
rejects with `PergamonInputError` and sends nothing.

`prospect` finds business prospects in public directories. `query` is a
business name, a category, or a substring of a license description, and
`location` is a US city with state or a postal code. The `mode` selects what
the recipe reads: `company` (the default) answers for one business and may
anchor it with `website` and `phone`; `market` reads a category across the
given area; `new_licenses` and `moves` read a Chicago municipal event window
and require both `start_date` and `end_date` (inclusive, `start <= end`) and
the location `Chicago, IL`. A directory listing is evidence that a business
exists, not of attribution or outreach permission; named contacts are listed
with their provenance, never guessed.

A `WorkflowReport` has status `preview`, `empty`, `complete`, `partial` or
`failed` only. A preview has non-empty typed `calls` and no `sources` or
`rows`; `complete` and `partial` have at least one row. `recipe` is the
normalized request and `conditional` lists follow-up reads the recipe may
perform. Evidence is checked with the same rules as `parseReport`: every cited
value must equal the record it names, in a source that answered. Use
`parseWorkflowReport(value)` to validate a stored report.

`refreshWorkflow(report)` needs a `complete`, `partial` or `empty` report with a
snapshot and reuses its recipe with `fresh: true`. The server rejects a
snapshot from a different workflow, inputs or `limit`; the client does not
recompute the snapshot hash. `workflowCsv(report)` rejects a report without rows
with `PergamonWorkflowCsvError`, which keeps the report and status. Errors use
the same classes as the question methods.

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
| `PergamonResponseError` | 2xx body was not JSON (or not a cited table) or did not match the contract |
| `PergamonWorkflowCsvError` | `/v1/workflows/export` refused a saved workflow report that has no rows; carries `status` and `report` |
| `PergamonCsvError` | `/v1/ask.csv` answered with JSON, or `/v1/ask/export` refused a report with no rows; carries `status` and the parsed `report` when available |

## Verifying against a real server

`test/live.mjs` starts a transient loopback `pergamon serve --ask` from this
checkout, asks a real question, fetches a cited URL, previews, refreshes,
exports CSV, and checks an honest offline response:

```sh
PERGAMON_PYTHON=/path/to/.venv/bin/python node test/live.mjs
```

Point it at an already running server with `PERGAMON_URL=http://127.0.0.1:8000`.
