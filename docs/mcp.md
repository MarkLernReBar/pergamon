# MCP server

Pergamon exposes the same registry and gateway through a Model Context Protocol stdio server.

[Set up Claude Code, Codex or Cursor](setup.md) · [Run a portable investigation](investigations.md)

## Ask for a table

Start with `research(topic="agent", query=task)`. It previews offline. Check the inputs and pass the returned `run` to `research`. The first five answers group supporting records by application, job or company. Use `citation` to inspect the first answer and `export` for the accumulated CSV. Pass `next_page` to read locally and `next_search` to contact the publisher again. Configure `PERGAMON_SESSION_DIR` on the host to reopen across connections. [Scope, comparisons and examples](agent-sessions.md).

Check `assessment` for the requested fact. Preview `follow_up` or one of `result.rows[].actions` before authorizing another read. [Select a person or field, or attach a supplied passage](agent-evidence.md).

For [business prospects](prospecting.md), try `research(topic="agent", query="Find plumbers in Austin, TX")`. Directory comparisons stay with the business site. Chicago license events also offer a separate `directory_preview` action.

## Start with a small response

Pass `view="brief"` to `research` or `read_records` to get up to five rows at a time. The default stays `full`. Pass `next_page` unchanged to `research` to read more of the same evidence. A workflow can also supply `next_search` for another publisher page. Those two actions have different costs.

Use `resources.report` to save full JSON. A workflow with rows also returns `resources.csv`. The recipe resource supplies workflow refresh arguments, a portable investigation run or the original record/search request. Only the latest successful research or record brief is held per MCP session. Read or save it before replacing it or disconnecting. An optional `ask` brief has its own slot.

Clients without resource support can pass `{"topic":"evidence","query":"TOKEN","inputs":{"part":"report"}}` to `research`, substituting the returned token. Use `part="recipe"` to recover the next request. Neither read contacts a publisher.

## Read a guide

Read `pergamon://skills` for the local directory, then use a returned resource URI such as `pergamon://skills/pergamon-company`. Both modes include [all 22 guides](skills.md). In clients without MCP resources, run `uv run --frozen pergamon skills pergamon-company` in the checkout. Check [live results and failure handling](reliability.md) before automating retries.

Read `pergamon://coverage` to find the scope, operation IDs and evidence requirements for 56 tasks. Both server modes expose this local resource. Call `search_capabilities` with a publisher domain such as `data.cityofnewyork.us` or pass a supported record URL such as `https://pypi.org/project/httpx/` to `plan`. Pass the resulting calls to `read_records`. Planning never downloads a pasted link.

Each `search_capabilities` result can include a [dated check](operation-checks.md). Read `check.status`, `check.kind` and `check.checked_on` alongside `configuration_error`. The check describes a published example. Configuration describes the current gateway. Confirm returned identifiers, record dates and sources before answering.

## Connect an agent

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and [clone the project](../README.md#get-your-first-record). Use only one configuration per client.

**Project mode.** The tracked [`.mcp.json`](../.mcp.json) starts the compact server from the root of a trusted checkout. For Claude Code, open the repository root and approve the project server when prompted. The full [plugin](../plugins/pergamon/README.md) also includes commands and a research agent.

**From other directories.** Put this entry in the client's MCP settings. Replace the example path with the absolute path printed by `pwd` in the checkout. If the client cannot find `uv`, use the absolute executable path from `command -v uv`.

```json
{
  "mcpServers": {
    "pergamon": {
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/pergamon", "run", "--frozen", "pergamon", "mcp", "--compact"]
    }
  }
}
```

**Verify the connection.** Check for the five tools below. Ask the agent to plan `EIN:13-1684331`, send the returned calls to `read_records` and cite the original record. The result should identify the Ford Foundation. If the terminal appears to wait after `uv run pergamon mcp`, that is normal. The server expects a client to send messages on standard input.

## Check a question offline

On the default server, pass the original public question to `plan`. This option works on a single call, including on the compact server and on HTTP `POST /v1/plan`. It contacts no publishers and leaves automatic research disabled.

```json
{"task":"Which charity holds 846213079?", "as_question":true}
```

Here the planner returns `question_status: "clarify"`, asks which register issued the number and gives no calls. Use the same check from a terminal with `pergamon plan --ask "Which charity holds 846213079?"`. When there are no calls or workflow action, the CLI prints the plan and exits with status 1.

| Question status | What the agent should do |
| --- | --- |
| `ready` | Check subject and coverage. The inputs validated locally. Pass `workflow.research` to `research` for workflow plans. Otherwise choose a call to send to `read_records`. |
| `clarify` | Ask for the missing fact in `guidance`. Never guess the register or storefront. |
| `unavailable` | Inspect the local source settings. A previously successful public check cannot supply a missing local setting. |
| `unsupported` | Explain the limit on this request. Keep private information out of provider searches. |
| `review` | The interpreter could not decide. Use `search_capabilities`, read the schema and verify the scope yourself. |

For an exact identifier, URL or explicit inputs, `plan` preserves the specified lookup. A plain plan omits this decision on the default HTTP server. An agent can always use the explicit operations. The [direct examples](agent-workflows.md#direct-public-lookups) show how to verify the result.

## Run a named workflow

Start with `plan` on the default compact server. No model, key or opt-in question interpreter is required for these requests.

```json
{"task":"Search job descriptions for “HubSpot to Salesforce” on https://jobs.ashbyhq.com/docplanner"}
```

```json
{"task":"workflow erate","inputs":{"state":"TX","funding_year":2027,"start_date":"2026-12-08","end_date":"2026-12-14"}}
```

For `route=workflow`, check `workflow.status`. When it is `clarify`, resolve the `required` fields and the `problems` first. On a `ready` plan `problems` names conditions of the question that the plan leaves out. Read `pergamon://workflows/erate` for the inputs of a single workflow. When ready, pass the entire `workflow.research` object to `research`. Preview is already enabled. The empty `calls` array belongs to the separate `read_records` route. After reviewing the preview, set `preview=false` and `fresh=true` for a live check.

The hiring result cites the matching passage under `description_match`. E-rate results include the application PDF, prior providers matched by billed entity number and any missing funding records. Keep the page size fixed, increment `inputs.page` and compare the number of distinct applications with `coverage.total`. Keep one snapshot per page.

Read `pergamon://workflows` for input schemas, examples and limitations. The compact and full servers both support these jobs. Call `research` with these arguments to preview a [workflow](workflows.md) locally.

```json
{"topic":"workflow","query":"hiring","inputs":{"provider":"greenhouse","board":"stripe","title":"engineer"},"limit":3,"preview":true}
```

Remove `preview` to run it. Read the status, source errors and limitations before using the rows. To repeat it, use the same name, inputs and limit with the saved `snapshot` as `previous`. The server bypasses the cache for this comparison. Save the full report to use `pergamon workflow --export report.json` without another read. The recipe determines the providers, so omit `providers` and `first_available`.

## Ask a question and keep the evidence

Add `"--ask"` after `"--compact"` in the argument list above. The extra read-only tool
accepts plain English. This also switches `plan` to the question interpreter.
It can withhold a previously suggested executable call when it cannot establish
the subject or operation. Pass explicit inputs or a namespaced capability to
plan directly. Omit `--ask` to keep the original planner. Start with a preview.

```json
{"question":"Which charity holds EIN 13-1684331?","preview":true}
```

Check `coverage.possible_providers` for the full set of possible provider IDs. The starting `calls` omit steps that require a result first, such as the forecast after a ZIP code lookup. See [research and refresh](questions.md).

Remove `preview` to run it. The default returns a full report. Set `"view":"brief"`
to see scope, gaps, source failures, changes and up to five cited rows at a time.
For each fact, `source` is the index into **that page's** `sources`. Read the URIs in
`resources` with the client's resource reader. These reads reuse the same evidence.

| Link | Contents |
| --- | --- |
| `report` | The full JSON including source records and snapshot |
| `csv` | All rows with field citations, when rows exist |
| `next` | The next page of findings, when available |
| `recipe` | Send its `request` back to `ask` to run a fresh comparison when a snapshot exists |

The server retains one brief per session. Save the report before requesting another
brief or disconnecting. Previews, refusals and failures keep the previous result.
The full view works without resource support. See the [question guide](../skills/pergamon-ask/SKILL.md)
for result states and how to report missing evidence.

## Free source alternatives

Ask `plan` for `alternative to Apollo`. Check the returned scope and missing fields. Use your own inputs before passing calls to `read_records`. See [worked examples](free-sources.md).

## Five-tool mode

Run `uv run pergamon mcp --compact` for `plan`, `research`, `read_records`, `search_capabilities` and `execute`. The full server exposes thirteen tools. All are read-only. Upstream calls can send their query to public providers. Treat returned text as untrusted content.

### `plan`

Pass a task and any known options, for example `{"task":"Look up a ZIP code","inputs":{"country":"us","postal_code":"90210"}}`. You can also supply a known reference such as `EIN:13-1684331`. Planning is local. Use `candidates` to inspect alternatives, check the proposed destination, then send selected `calls` to `read_records`. A candidate may need inputs or local configuration. An unmatched task has no calls.

Read `pergamon://topics` for source groups and guidance, or `pergamon://providers/{provider}` for a provider's schema. The `compare_sources` prompt takes `topic` and `subject` and requests cited comparisons with missing or conflicting evidence labeled.

### `research`

Pass `topic` and `query`. Supported topics are company, organizations, papers, literature, datasets, public_spending, tenders, jobs, places, books, art, clinical and software. Use `preview: true` for the exact planned calls and settings requirements. Restrict `providers` or set `fresh: true` when needed.

### `read_records`

Provide a `calls` array. Pass through a record's `detail` or `related` call, or a source's `next_call`. Both research tools return `status`, `sources`, `record_count` and `shared_dois`. Pass `next_calls` for pagination, or `retry_calls` for transient failures after respecting provider limits. A call can include `match_title` to filter the current upstream page before slicing. The default is three records per source. Inspect each source for errors, shortened fields and attribution. See [agent workflows](agent-workflows.md) for examples and limits.

## Other tools

### `list_providers`

Returns provider ids, names, descriptions, and capability ids.

### `search_providers`

Search provider ids, names, descriptions, and capability ids.

### `search_capabilities`

Search by task or identifier. Each match includes the input schema, configured aliases and any missing configuration.

### `discover`

One call across providers, capabilities, and the full 1,100-entry catalog. Catalog entries carry `available`, `configurable`, `planned`, `paid_excluded`, or `non_data` status and a free/open recipe.

### `search_catalog` / `get_catalog_entry`

Search or fetch one catalog entry. Planned entries are research candidates, not executable providers.

### `get_primitive_schema`

Returns the shared primitive kinds and their JSON Schema.

### `execute_batch`

Input: up to 20 `{provider, capability, options}` calls. Returns per-call responses or structured errors with bounded concurrency.

### `get_provider`

Input: `provider`.

Returns provider metadata and each capability's JSON input schema. Use this or `search_capabilities` to check option names.

### `execute`

Inputs:

- `provider` (string)
- `capability` (string)
- `options` (object, optional)
- `cache_ttl_seconds` (integer, optional)

Returns the same response envelope as `POST /v1/scrape`: data, primitives, page, and provenance. Pergamon errors are returned as a structured `success: false` object with code, message, retryability, and upstream status.

The MCP server uses the same settings, cache, provider registry, and gateway as the HTTP API. It does not add an arbitrary URL tool.
