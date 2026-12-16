# Run a repeatable research workflow

[Edit the examples in your browser](https://marklernrebar.github.io/pergamon/workflows.html) or run `pergamon workflows` from an installed copy. The editor builds commands on your device. The example rows are [saved excerpts](assets/workflow-results.json). Run new requests in your own CLI, Python process or gateway.

## Check a company list

Run `pergamon serve --ask` and open [Company watchlist](http://127.0.0.1:8000/ask/watch.html). Paste a CSV or open a file. To try the same posting as the [migration example](https://marklernrebar.github.io/pergamon/#crm-migration), paste these rows and set **Job description filter** to **HubSpot to Salesforce**.

```csv
company,provider,board,lei
Docplanner,ashby,docplanner,
GitHub,,,6354003LMZZAKOPXLX69
```

The company header is required. Add an LEI (Legal Entity Identifier) for an exact company lookup. Supply a verified board and provider for hiring. Name matches are candidates. For federal awards, turn on the USAspending option and set the award dates.

**Review targets offline** shows which lookups will run. The file is parsed in the browser. **Run watchlist** sends each lookup through your gateway. Company names or LEIs go to GLEIF, board IDs go to the named job publisher and optional recipient searches go to USAspending. The gateway checks the phrase locally. Review the gaps and source links. Download the CSV for individual records and save the watchlist in this browser to retain the snapshots. Browser storage can be cleared or fill up.

Reopen a saved list and choose **Refresh & compare**. Refresh is manual. A missing row in a bounded result is unobserved. Review failed lookups before saving a new baseline. Editing the inputs starts a separate comparison.

## Follow the Texas filings

[Change the state and dates](https://marklernrebar.github.io/pergamon/workflows.html#erate) or start from the installed CLI.

```sh
pergamon plan "workflow erate" --inputs '{"state":"TX","funding_year":2027,"start_date":"2026-12-08","end_date":"2026-12-14"}' --recipe > texas.json
pergamon workflow --recipe texas.json --preview
pergamon workflow --recipe texas.json --fresh > page-1.json
pergamon workflow --export page-1.json > page-1.csv
```

The date window includes both endpoints. Raise `inputs.page` by one per run and keep the limit constant. Save each report separately. Count `form470:` rows against `coverage.total`. Each `frn:` row is a prior-year funded request linked by billed entity number. A partial report still preserves applicants without a funding match. The [Form 470 data](https://datahub.usac.org/d/jt8s-3q52) and [funding records](https://datahub.usac.org/d/qdmp-ygft) can change. Review the actual bid documents for deadlines, amendments and terms. [Check the recorded run](benchmarks/0.10/workflows.json).

Each `rfp:` row points to an attachment and the original application. Keep these separate from applicants and prior funded requests when totaling costs. [Inspect the documents](documents.md), [compose a reusable investigation](investigations.md) or [watch for changes](monitoring.md).

## Find an explicit migration

```sh
pergamon plan 'Search job descriptions for "HubSpot to Salesforce" on https://jobs.ashbyhq.com/docplanner' --recipe > migration.json
pergamon workflow --recipe migration.json --preview
pergamon workflow --recipe migration.json --fresh > postings.json
pergamon workflow --refresh postings.json > comparison.json
```

The filter checks a case-insensitive phrase before limiting results. It normalizes whitespace and returns an excerpt in `description_match`. Inspect the original posting and `sources[].unsearched` before drawing conclusions. The [saved example](assets/fieldwork.json) includes five other postings that named both products. The [recorded run](benchmarks/crm-migration.json) checked the single phrase match. A future run can differ as listings change.

## Start with a reviewed watchlist

Open [Compare bank branches](https://marklernrebar.github.io/pergamon/workflows.html#recipe/branch-deposits). The editor shows the bank certificate, state, year and per-source limit. Choose **Save recipe**. In the directory containing the download, run the installed CLI.

```sh
pergamon workflow --recipe pergamon-branch-deposits.json --preview
pergamon workflow --recipe pergamon-branch-deposits.json > branches.json
pergamon workflow --export branches.json > branches.csv
pergamon workflow --refresh branches.json > changes.json
```

Check that the institution and offices have the same FDIC certificate. Each branch amount is in thousands of US dollars. Use the survey date on the branch row when citing it. A new year or bank needs a fresh baseline.

The [gallery](assets/recipes.json) stores a title, summary, stable link ID and portable `recipe`. Send only that last object to the gateway. Opening a link or editing a file never runs a query. The [field notes](benchmarks/0.8/README.md) link to the seven original examples and explain how to repeat the checks.

## Track a hiring board

Start in a checkout with [uv installed](https://docs.astral.sh/uv/getting-started/installation/). Review where a request will go, save a result, export that exact result and check for changes later.

```sh
uv run --frozen pergamon workflows hiring
uv run --frozen pergamon workflow hiring --inputs '{"provider":"greenhouse","board":"stripe","title":"engineer"}' --limit 3 --preview
uv run --frozen pergamon workflow hiring --inputs '{"provider":"greenhouse","board":"stripe","title":"engineer"}' --limit 3 > jobs.json
uv run --frozen pergamon workflow --export jobs.json > jobs.csv
uv run --frozen pergamon workflow --refresh jobs.json > next.json
```

Use a new output file for a refresh. Shell redirection can truncate the input if the paths are the same. A report records the recipe, calls, rows, source responses and a snapshot for comparison. Export reads the existing report without calling a publisher. Keep the JSON alongside the CSV to inspect the underlying records.

## Choose a recipe

| Name | Give it | Check before acting |
| --- | --- | --- |
| [`prospect`](prospecting.md) | Business name or category and city, or dated Chicago license events | Compare the site, named principals and conflicting directory claims. Review a local CSV with `pergamon prospects FILE`. |
| `company` | An LEI, a legal name with optional jurisdiction, or a CIK with an explicit filing source | One exact legal name in an exhaustive search can lead to a parent lookup. Select a candidate by LEI if the name is ambiguous. GLEIF reports accounting parents. A CIK selects issuer and filing records. |
| `market` | A French NAF activity code and department | Each row identifies an active legal entity and an open establishment in the department. Sole traders and other pages are outside this sample. |
| `hiring` | A publisher, employer board ID and optional title and description filters | Greenhouse, Lever, Ashby and Workable publish vacancies. Confirm the board belongs to the employer. Job advertisements cannot establish actual hires. |
| `spending` | Keywords or a recipient name, plus start and end dates | Check the USAspending award identifier and recipient UEI. Award amounts can change and need separate evidence of payment. |
| `financials` | A filing source, CIK, taxonomy, concept, unit and form | A later filing can report the same period. Retain the accession and period when comparing figures. The default taxonomy is us-gaap. |
| `paper` | A DOI or doi.org URL | Crossref and Europe PMC are checked first. If needed, the workflow tries OpenAlex and, when Crossref lacks an exact match, DataCite. Only an exact DOI can link indexes. Reference and update coverage depends on the deposits. |
| `licenses` | A supported local register, business name and optional industry | Check jurisdiction, status and dates. A registration alone cannot establish that premises are operating. |
| `erate` | State, funding year and certification dates | Match prior funding by billed entity. A prior end date cannot establish a bid deadline. |
| `growth-signals` | Texas business name and optional license type | Check the identity and license status. |
| `counterparty-risk` | US DOT number and name | Confirm the entity for each possible name match. |
| `property-risk` | Latitude, longitude and state | Check the flood panel and storm dates for the location. |
| `monitor` | A list of 1–20 registered record calls | Each call has its own row keys. Preserve the order when reusing the recipe. Monitoring happens when you request a refresh. |

See [all input schemas and runnable examples](assets/workflows.json) and the [live checks](benchmarks/0.6/README.md). For US issuer and financial workflows, choose `edgar-snapshot` after [importing an archive](public-filings.md) or `sec` with a configured operator contact. Check the import dates before using the archive.

## Share a watchlist

A watchlist is a portable JSON request. Share the recipe after checking the inputs for confidential information. Each recipient can run it on a gateway with the required providers enabled. This example watches the package record for HTTPX.

```json
{
  "workflow": "monitor",
  "inputs": {
    "calls": [
      {"provider": "pypi", "capability": "packages.get", "options": {"project": "httpx"}}
    ]
  },
  "limit": 1
}
```

Save the request as `watch.json`. In the [editor](https://marklernrebar.github.io/pergamon/workflows.html#monitor), **Open a recipe** loads it in preview mode. **Save recipe** downloads the edited file. Check the inputs before sharing them. The editor keeps the contents on your device.

A recipe has only `workflow`, `inputs` and an optional `limit` (default 5). Review the plan before contacting publishers. The same file can travel between installations.

```sh
uv run --frozen pergamon workflow --recipe watch.json --preview
uv run --frozen pergamon workflow --recipe watch.json > watch-result.json
uv run --frozen pergamon workflow --refresh watch-result.json > watch-next.json
uv run --frozen pergamon workflow --export watch-next.json > watch-next.csv
```

Use `--recipe -` to read from standard input. Pass `--fresh` or `--preview` on the command. A result file contains retrieved data, citations and a comparison baseline. Use `--refresh` with that file when you want to measure changes.

To use the same recipe over HTTP, start `uv run --frozen pergamon serve` and use another terminal.

```sh
curl -fsS http://127.0.0.1:8000/v1/workflows
curl -fsS -H 'Content-Type: application/json' --data-binary @watch.json http://127.0.0.1:8000/v1/workflows/run > watch-result.json
curl -fsS -H 'Content-Type: application/json' --data-binary @watch-result.json http://127.0.0.1:8000/v1/workflows/export > watch.csv
```

For an HTTP preview, add `"preview": true` to the request. To refresh, submit the returned `recipe` with its report's `snapshot` as `previous`. A different workflow, different inputs or a different limit requires a new baseline. The optional `--ask` switch only controls natural-language questions.

For [MCP](mcp.md#run-a-named-workflow), use the existing `research` tool. [Python](python-client.md) and [TypeScript](../clients/typescript/README.md) expose typed requests and helpers for refresh and CSV export.

## Interpret the evidence

- Inspect `coverage.possible_providers`, `calls`, `conditional` and `alternatives` before execution. The limit applies to each starting window. Linked details can add calls or rows. Check continuations in `sources[].next_call`.
- Each field names a source index, record ID and path. Follow them to the compact record and its provenance. Inspect `links`, `gaps` and `conflicts` before combining rows. CSV carries the citations in `field_sources`.
- A refresh bypasses cached reads. Compare `added`, `changed`, `unchanged`, `removed` and `unobserved`. A missing row counts as removed only when the new window is exhaustive. A partial page or outage can leave a record unobserved. Keep the last good baseline if a refresh fails.
- A CLI exit code of 0 means a completed run or a requested preview. Partial results exit 3, empty results 4 and failed reads 1. Read the report's status even when the HTTP request succeeded.
