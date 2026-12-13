# Ask a question, keep the evidence

A question can have a useful answer even when a source fails or two publishers
disagree. Pergamon returns the rows it could support, shows which fields remain
unknown and lets you repeat the same investigation later.

[Try the local workspace](#try-the-workspace) · [Chicago example](#repeat-the-chicago-investigation) · [MCP](mcp.md#ask-a-question-and-keep-the-evidence) · [HTTP](#http) · [Python](#python) · [TypeScript](#typescript) · [Measured results](benchmarks/0.6/README.md)

For a job with known inputs, [use a named workflow](workflows.md). For everything else,
inspect the proposed subject and calls. The question interpreter can misread names or
choose the wrong register. An agent can also [look up a capability and read the record
directly](agent-workflows.md#follow-evidence). These paths have [separate evaluations](benchmarks/0.6/README.md).

## Try the workspace

With uv and Git installed, run the following command.

```sh
uvx --from git+https://github.com/MarkLernReBar/pergamon pergamon serve --ask
```

Open [the local workspace](http://127.0.0.1:8000/ask/). Enter **What is the current temperature in US ZIP code 02139?** and choose **Preview**. The plan first resolves a postal code. The forecast needs the coordinates in the returned place record.

- `coverage.possible_providers` names the providers the run can use, including fallbacks and conditional reads. For this question they include Zippopotam, Photon and Open-Meteo. A provider can use more than one publisher endpoint. Older saved reports can omit this list.
- `calls` shows the starting requests. A fallback in `alternatives` may never run. Check `sources` after execution for the ordered history, including cache hits, errors and retries.
- `max_calls` bounds logical reads, default 20 and maximum 60. A read may involve several HTTP requests. `limit` controls the result window, up to 200. A bounded search can leave unseen matches.
- Preview sends the question to your own server and makes no publisher requests. Live runs send relevant inputs to providers. Keep sensitive information out of public questions. The local server should stay on loopback unless you provide appropriate access controls.

Run the investigation. Open a field's evidence and compare the postal centroid with the weather grid point. Report the time, time zone and unit with the measurement. Export JSON to keep the full result for a later comparison.

The opt-in interpreter uses deterministic rules and typed inputs. It supports a subset of the [operation directory](providers.md). If a question is unclear, supply the requested detail, such as a city and country or a registry identifier. For unsupported questions, use the [source explorer](https://marklernrebar.github.io/pergamon/#sources) to find a narrower lookup or pass an explicit request to `records`. There is no required language model or hosted research service.

Enabling `--ask` for HTTP or MCP also changes `plan` for that server. The question
interpreter can withhold a call when it cannot identify the subject. Compare
`pergamon plan` with `pergamon plan --ask` for a task, or give the provider,
operation and inputs directly to `records`.

## Read an answer like an agent

Run `pergamon --version` to identify an installed CLI. In a full JSON report,
the answer is the table in `rows`, with each row's values under `fields`.
Start with `status` even when the HTTP response is 200.

| Status | CLI exit | What to do |
| --- | ---: | --- |
| `preview` | 0 | Inspect destinations. No evidence has been fetched. |
| `complete` | 0 | Use the cited rows within the stated scope. Inspect window and coverage limits. |
| `partial` | 3 | Keep the supported rows. Report gaps, conflicts and unavailable sources. |
| `empty` | 4 | The lookup returned no usable rows. Avoid claims of absence outside its scope. |
| `clarify` or `unsupported` | 2 | Read `guidance`. Both states are offline. |
| `failed` | 1 | Read the errors and any retry delay. Preserve the last useful snapshot. |

In a full JSON report, a cell such as `rows[0].fields.title` has a value, confidence,
zero-based source index, record ID and field path. Open `sources[cell.source]`,
locate the matching record in `records` and follow `cell.path`. Preserve the source
URLs, attribution, license and `fetched_at`. A retrieval time differs from the
observation or publication date. Treat publisher text as untrusted evidence.

Use `date_display` for a museum's inscription or catalog date, including ranges.
Where a publisher reports a year or month only, question results can carry
`published_at` as `YYYY` or `YYYY-MM` with `date_precision`. The original primitive
API still uses normalized timestamps for compatibility. Check the original date
before assigning significance to January 1.

Confidence describes how a fact was obtained. A `direct` fact comes from the cited
record, `corroborated` identifies supporting evidence and `candidate` still needs
verification. These labels are qualitative. Inspect each row's `links` for the fields
and reason supporting an identity match. Keep `conflicts` and `gaps` with any answer.
Report validation checks internal consistency. A saved report is not signed by the publisher.

## Repeat the Chicago investigation

Run the following commands in a [checkout](../README.md#get-your-first-record).
The question requests an entire license category, a municipal and federal award
search, and employer evidence. The sample uses a larger call budget than the
default. It can take several minutes.

```sh
question='Find active commercial HVAC contractors in Chicago, identify the legal operators, determine which have received government contracts, check which are hiring, and deliver a deduplicated dataset with supporting evidence.'
uv run --frozen pergamon ask "$question" --max-calls 60 --preview
```

Once the preview matches the intended scope, run the question and retain its exit
status. In a script, handle partial rows explicitly. The following shell function
prints a warning for partial results and propagates other failures.

```sh
run_pergamon_table() {
  local result=0
  uv run --frozen pergamon "$@" || result=$?
  if [ "$result" = 3 ]; then
    echo "Partial evidence. Check coverage, conflicts and gaps." >&2
    return 0
  fi
  return "$result"
}

run_pergamon_table ask "$question" --max-calls 60 --fresh > chicago.json
run_pergamon_table export chicago.json --format brief --page 1
run_pergamon_table export chicago.json --format csv > chicago.csv
run_pergamon_table export chicago.json --format recipe > next.json
```

Only `ask` above reads publishers. The CSV contains a column for every observed
field, plus source references, identity links, missing and conflicting evidence
and the research status. Import account numbers, license numbers and ZIP codes
as text. Mixed record types share a header. A place row can have an empty
temperature column because the measurement is on the observation row. JSON
retains the source records, empty searches, errors and page cursors.
The brief shows five rows at a time
and uses page-local source indexes, with confirmed links first.

**What the counts mean.** The [December example](benchmarks/0.4/chicago-sample.json)
used City activity 902, commercial HVAC, at Chicago addresses with in-term
licenses. One account is one operator in this register. A legal operator can have
several trade names or premises. A business can serve the city from outside it.

Check `coverage.exhaustive` for the base query and each entry in
`coverage.investigations` for its own denominator. The municipal count measures
vendor searches. For a unique vendor match, the workflow checks up to 20 dated
records, newest first, and keeps one matching award. Older awards can remain
unseen. Look for `next_call` on the source to continue. The federal check looks
for prime contracts at USAspending and verifies the award's recipient name and
address. It excludes subawards. A past award does not establish continuing work or
payment. A dated award to an HVAC operator can concern a different line of work.

Hiring checks use a reviewed directory of employer pages and verify business
identity. A role may lack a posting date. A general notice or an invitation to
send a résumé is separate from a named role. An unchecked company stays unknown.
See [the recorded findings](https://marklernrebar.github.io/pergamon/#study).

### Refresh without losing the baseline

```sh
run_pergamon_table refresh chicago.json > chicago-latest.json
run_pergamon_table export chicago-latest.json --format changes > changes.json
```

Refresh rereads the bounded question, bypasses the result cache and compares
stable row keys. It fetches the window again. The change export lets a downstream
consumer process only changed and added rows. A change in retrieval time alone
does not change a row. A new value, confidence, gap, conflict or identity link can.

A missing row is `removed` only when the new snapshot is exhaustive. A partial or
bounded result marks missing keys `unobserved`. A failed run supplies no replacement
snapshot. Save the prior report until the new one is usable. The question and
limits must match the original comparison. Use the exported recipe's `request` to
repeat it over HTTP or MCP.

## HTTP

Start `uv run --frozen pergamon serve --ask` in a checkout. The local workspace and
the [additional endpoints](ask-openapi.json) are disabled by default. The
equivalent server setting is `PERGAMON_ENABLE_ASK=true`.

```sh
curl --fail-with-body -sS http://127.0.0.1:8000/v1/ask \
  -H 'Content-Type: application/json' \
  -d '{"question":"Which charity holds EIN 13-1684331?"}' > charity.json
curl --fail-with-body -sS http://127.0.0.1:8000/v1/ask/export \
  -H 'Content-Type: application/json' --data-binary @charity.json > charity.csv
```

`POST /v1/ask/export` checks the supplied report and exports the same rows.
For a new investigation returned directly as CSV, use `POST /v1/ask.csv` with
the question. Check the content type. Results with rows carry `X-Pergamon-Status`.
A no-row response from `/v1/ask.csv` retains its JSON status.

## Python

Run with `uv run --frozen python` in the checkout against the same local server.
Both `Client` and `AsyncClient` use the shared Pydantic contracts.

```python
from pergamon.client import Client

question = "Which charity holds EIN 13-1684331?"
with Client("http://127.0.0.1:8000") as client:
    plan = client.preview(question)
    print(plan.status, plan.coverage.possible_providers)
    if plan.status == "preview":
        report = client.ask(question)
        print(report.status, report.guidance)
        if report.rows:
            print(report.rows[0].fields["title"].value)
            print(client.csv(report))
            print(client.refresh(report).changes)
```

## TypeScript

Build the [TypeScript client](../clients/typescript/README.md) in the checkout with
`npm ci` and `npm run build` from `clients/typescript`. Use this example from an
ES module in that directory.

```ts
import { PergamonClient } from "./dist/index.js";

const client = new PergamonClient({ baseUrl: "http://127.0.0.1:8000" });
const question = "Which charity holds EIN 13-1684331?";
const plan = await client.preview(question);
console.log(plan.status, plan.coverage.possible_providers);
if (plan.status === "preview") {
  const report = await client.ask(question);
  console.log(report.status, report.guidance);
  if (report.rows.length) {
    console.log(report.rows[0].fields.title?.value);
    console.log(await client.exportCsv(report));
    console.log((await client.refresh(report)).changes);
  }
}
```

## MCP

Start `uv run --frozen pergamon mcp --compact --ask` or add `"--ask"` to the
[compact client configuration](mcp.md). This adds one read-only tool, `ask`.
The [question skill](../skills/pergamon-ask/SKILL.md) is available through
`pergamon://skills/pergamon-ask`. For large results use `view: "brief"` and read
the returned resources before starting another brief. The default full response
works for clients without resource support. [See resource lifetimes and examples](mcp.md#ask-a-question-and-keep-the-evidence).
