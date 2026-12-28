![Pergamon — Public data for AI agents](docs/assets/pergamon.webp)

[![CI](https://github.com/MarkLernReBar/pergamon/actions/workflows/ci.yml/badge.svg)](https://github.com/MarkLernReBar/pergamon/actions/workflows/ci.yml)
[![Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-102561.svg)](LICENSE)
[![Python 3.11 or later](https://img.shields.io/badge/Python-3.11%2B-102561.svg)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-5_read--only_tools-102561.svg)](docs/mcp.md#five-tool-mode)

**Which schools are looking for a new internet contract? Which company is moving from HubSpot to Salesforce?** Pergamon gives your agent public records it can cite, export and check again. It runs on your machine without a model key.

[**Explore 30 Texas internet requests**](https://marklernrebar.github.io/pergamon/#texas-bids) · [**Find the migration in a job ad**](https://marklernrebar.github.io/pergamon/#crm-migration) · [**Check your own list**](#use-the-local-workspace)

The Texas example connects 30 filings to 54 bid documents and 56 earlier funding records. Those records report $2.31 million in prior-year pre-discount costs. The new bids have no value assigned here. Open the solicitation, inspect a cost or download the filtered CSV. The hiring example shows why the wording matters. Six Docplanner postings mentioned both systems. One described the switch. Both examples were saved on December 15, 2026. [Inspect the data](docs/assets/fieldwork.json).

[Connect an agent](#connect-an-agent) · [Browse 1,874 providers](https://marklernrebar.github.io/pergamon/#sources) · [Choose a workflow](https://marklernrebar.github.io/pergamon/workflows.html) · [22 agent skills](docs/skills.md) · [See a real investigation](https://marklernrebar.github.io/pergamon/#study) · [Evidence](docs/benchmarks/0.9/README.md)

## Add it to Claude

With [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git installed, run this in Claude Code.

```text
/plugin install pergamon --marketplace MarkLernReBar/pergamon
```

Restart Claude Code, then ask *Who got a new restaurant license in Chicago this month?* [What the plugin includes](plugins/pergamon/README.md).

## Install it once

With [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git installed, run the following commands.

```sh
uv tool install git+https://github.com/MarkLernReBar/pergamon
pergamon doctor
pergamon setup codex
```

The last command previews the configuration. Run `pergamon setup codex --apply` to install it. [Claude Code and Cursor](docs/setup.md) work the same way. [Run Python in-process](docs/python-client.md) with `Local` or `AsyncLocal`. [Install the TypeScript client](clients/typescript/README.md) against your own gateway.

## Ask specific questions about companies

How many trucks does it run? How big is the warehouse? When was the last round, and how much? Who is it hiring? Pergamon matches the question to the public source that holds the answer.

```sh
pergamon facts "how many trucks does a company have"
pergamon call fmcsa-safer carriers.get --options '{"query":"264184"}'
pergamon call sec-form-d offerings.search --options '{"query":"Space Exploration Technologies"}'
```

The same command sizes a market, lists public buyers and finds open federal bids. None of these needs a key.

```sh
pergamon call census-business-counts establishments.count --options '{"naics":"621210","state":"TX"}'
pergamon call sam-opportunities notices.search --options '{"query":"janitorial","limit":5}'
pergamon call fedramp-marketplace products.search --options '{"query":"Okta"}'
```

Lists by fleet size, such as Ohio plumbers with 10 or more trucks, use `fmcsa-fleets`. It needs no key. To search by cargo or see the newest weeks, add a [free Socrata token](https://dev.socrata.com/docs/app-tokens) to `~/.config/pergamon/.env` as `PERGAMON_SOCRATA_APP_TOKEN=...`.

City and state tables can be filtered, sorted and counted. This asks New York for warehouses over 500,000 square feet.

```sh
pergamon call portal-data-cityofnewyork-us records.query --options '{"dataset_id":"64uk-42ks","filters":[{"column":"bldgclass","op":"starts_with","value":"E"},{"column":"bldgarea","op":"gte","value":500000}],"select":["ownername","address","bldgarea"],"order_by":"bldgarea","descending":true,"include_total":true}'
```

Plants, hospitals, nursing homes and doctors need no key.

```sh
pergamon call epa-plants plants.search --options '{"parent":"Tyson","state":"AR"}'
pergamon call cms-care-compare nursing-homes.search --options '{"state":"TX","min_beds":150,"changed_owner":true}'
```

[See every fact, its source and what is not public](skills/pergamon-sales-research/SKILL.md) · [Check the 200-question test](scripts/acceptance/sales/README.md) · [Instructions for agents](AGENTS.md)

## Find prospects from public records

Which Chicago businesses just received a retail food license? Start with a city record and its listed principals. Then compare business profiles from AllBiz, BBB and Yellow Pages. The local CSV keeps the original event ID and flags conflicting addresses.

```sh
pergamon agent "Find new retail food licenses in Chicago, IL from 2026-11-01 to 2026-12-14" --limit 20 --run --csv events.csv
pergamon prospects events.csv
```

The second command previews directory searches offline. [Check selected rows, enrich your own CSV or search a local market](docs/prospecting.md) · [Edit a request](https://marklernrebar.github.io/pergamon/workflows.html#prospect)

**Need the buyer's contact on an open contract?** Try `pergamon agent "Find published buyer contacts for open UK software contracts"`. The result can supply the exact next read for each notice. [Follow a record, select one person or bring back evidence from your own reader](docs/agent-evidence.md).

## Ask once and keep the evidence

Give the agent a question. The first command previews the exact sources offline. The second checks up to two pages of filings and writes a cited spreadsheet.

```sh
task='Which Texas schools and libraries requested internet service for FY 2027 from Dec 8 to 14, 2026?'
pergamon agent "$task" --max-pages 2
pergamon agent "$task" --run --max-pages 2 --session-dir "$HOME/.local/share/pergamon/texas" --csv buyers.csv
```

The first five answers show the applicants, prior providers, historical costs and document counts. The file includes every collected application. In the saved example two applicants had no prior funding match, so the command reports partial coverage (exit 3). Use the returned session ID to check a citation, resume or compare a fresh run. [CLI, Python and MCP examples](docs/agent-sessions.md).

## Get your first record

Try a historical US Supreme Court citation with [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git. No account, model or publisher key is needed for this example.

```sh
uvx --from git+https://github.com/MarkLernReBar/pergamon pergamon call us-reports cases.search --options '{"volume":347,"first_page":483}' --compact
```

Look for *Brown v. Board of Education* and the decision date. The record links to the report and includes a `detail` call to read the selected opinion. [Try more public sources](docs/agent-workflows.md#direct-public-lookups).

### Use the local workspace

Start the workspace with uv and Git.

```sh
uvx --from git+https://github.com/MarkLernReBar/pergamon pergamon serve --ask
```

Open the [company watchlist](http://127.0.0.1:8000/ask/watch.html) and choose **Load starter list** or paste your own CSV. Review the targets offline. Running sends individual lookups through your gateway to the listed publishers. Save the watchlist in this browser, reopen it later and choose **Refresh & compare**. [Follow the walkthrough](docs/workflows.md#check-a-company-list).

For one question, open [the local workspace](http://127.0.0.1:8000/ask/). Try **Which charity holds EIN 13-1684331?** Preview shows where the question will go. Run it to see the Ford Foundation, the register entry and the retrieval time. This example needs no API key.

Prefer a terminal? The checkout uses the locked dependencies.

```sh
git clone https://github.com/MarkLernReBar/pergamon.git
cd pergamon
uv run --frozen pergamon ask "What is the current temperature in US ZIP code 02139?" --preview
uv run --frozen pergamon ask "What is the current temperature in US ZIP code 02139?"
```

The first call plans offline. The second resolves the ZIP code, passes the coordinates to a weather service and returns the place and the reading with separate citations. The [question guide](docs/questions.md) covers the CLI, MCP, HTTP, Python and TypeScript.

## Follow a filing into the documents

[Download the Texas recipe](https://marklernrebar.github.io/pergamon/recipes/texas-internet.json) into your working directory. This narrower example covers December 11 and reads Klein ISD’s attachments.

```sh
pergamon investigate texas-internet.json --preview
pergamon investigate texas-internet.json --fresh > findings.json
```

The original district documents give January 15, 2027 as the proposal deadline. The January 8 field concerns when a contract can be signed. The [saved investigation](docs/benchmarks/0.10/README.md) explains how to check both dates and why the overall result was partial. [Write your own recipe](docs/investigations.md).

## Run a workflow again tomorrow

Run `pergamon watch recipe.json --state baseline.json --interval 3600` for hourly comparisons while the command is running. Omit the interval for a single check. [See what changed, with sources](docs/monitoring.md).

[Choose a workflow](https://marklernrebar.github.io/pergamon/workflows.html), edit its inputs, then use **Copy for agent** or copy the CLI command, HTTP request or MCP tool call. **Save recipe** downloads the inputs as JSON. Open the file in the editor or preview it locally with `pergamon workflow --recipe pergamon-hiring.json --preview`. Twelve workflows cover E-rate requests, company records, local markets, jobs, public spending, financial history, papers, licenses, change tracking, licensed growth signals, counterparty screening and property risk.

[Open a ready-made watchlist](https://marklernrebar.github.io/pergamon/workflows.html#recipe/branch-deposits) to compare one bank’s branches, or try software releases, unemployment, journal articles, photo credits, contractor licenses or hospital beds. The [0.8 field notes](docs/benchmarks/0.8/README.md) show what each returned and how to repeat the checks.

For example, save a sample of openings and check it again later.

```sh
uv run --frozen pergamon workflow hiring --inputs '{"provider":"greenhouse","board":"stripe","title":"engineer"}' --limit 3 > jobs.json
uv run --frozen pergamon workflow --export jobs.json > jobs.csv
uv run --frozen pergamon workflow --refresh jobs.json > next.json
```

Each exported field carries its source. A vacancy missing from a limited page is marked unobserved. Only an exhaustive fresh result can establish removal. [Read the workflow guide](docs/workflows.md) or [inspect a recorded run](docs/assets/workflow-results.json).

## From a question to a dataset

> Find active commercial HVAC contractors in Chicago, identify the legal operators, determine which have received government contracts, check which are hiring, and deliver a deduplicated dataset with supporting evidence.

[Inspect six operators and the original sources](https://marklernrebar.github.io/pergamon/#study) from a live run on December 12, 2026. Pergamon grouped in-term Chicago commercial HVAC licenses by City account and checked the operator names and addresses against procurement records and employer pages.

| Finding | Evidence and limits |
| --- | --- |
| **50 operators** | All 50 accounts in that City license category with a Chicago address. Firms licensed elsewhere may also serve Chicago. |
| **2 confirmed awards** | One City purchase order and one federal prime contract. The run checked 50 accounts locally and 44 in the federal search. A dated award can be historical. |
| **8 roles at 3 employers** | The job listings were undated. A fourth employer posted a separate hiring notice. For the other 46, hiring remained unknown. |

The result is **partial**. [Run the investigation, export the same evidence as CSV and check what changed](docs/questions.md#repeat-the-chicago-investigation). Follow the [field-level checks](docs/benchmarks/0.4/README.md) to see how the records were reconciled.

## Find the right public record

Start with a task, a publisher or a record link. These three commands work offline.

```sh
uv run --frozen pergamon coverage hiring
uv run --frozen pergamon search data.cityofnewyork.us
uv run --frozen pergamon plan https://pypi.org/project/httpx/
```

For hiring, a known employer board can show openings. It cannot confirm a hire. The [task directory](docs/assets/coverage.json) lists the starting operations and what to verify across 56 tasks. In MCP, read `pergamon://coverage`.

To fetch the package and its source citation, pass the plan to the gateway.

```sh
uv run --frozen pergamon plan https://pypi.org/project/httpx/ | uv run --frozen pergamon records -
```

[Follow a filing, check a correction, or list podcast episodes](docs/agent-workflows.md#specialist-lookups).

## Check agreement across sources

Do two search results mean two different papers? From the checkout, select two indexes explicitly.

```sh
uv run --frozen pergamon research papers 10.1038/nature12373 --provider crossref --provider pubmed --limit 2
```

[Crossref](https://doi.org/10.1038/nature12373) and [PubMed](https://pubmed.ncbi.nlm.nih.gov/23903748/) each returned *Nanometre-scale thermometry in a living cell*. The [recorded run](docs/quickstart.json) found **one paper in two indexes**. Here are two fields from the response.

```json
{
  "record_count": 2,
  "shared_dois": {
    "10.1038/nature12373": [
      "crossref:10.1038/nature12373",
      "pubmed:23903748"
    ]
  }
}
```

Open `sources` for each index’s records, URLs, retrieval time and attribution. Check the status of each source before drawing a conclusion. Remove the two `--provider` flags to include [Europe PMC in the comparison](docs/agent-journeys.json). If a source times out, Pergamon keeps the other records and returns `retry_calls` for retryable failures.

## Start with a question

| Question | How Pergamon follows the evidence |
| --- | --- |
| Which nonprofit owns EIN 13-1684331? | [Resolve the EIN](https://marklernrebar.github.io/pergamon/?provider=propublica-nonprofits&operation=organizations.get#sources) to the Ford Foundation and its original registry record. |
| What’s the temperature in ZIP code 90210? | [Look up the postal code](https://marklernrebar.github.io/pergamon/?provider=zippopotam&operation=postal.lookup#sources) and pass the returned coordinates to Open-Meteo. |
| Which *Water Lilies* does Chicago hold? | [Search the Art Institute](https://marklernrebar.github.io/pergamon/?provider=artic&operation=artworks.search#sources) and reopen the museum record by its object ID. |
| Where’s Apple’s latest annual report? | [Filter SEC filings](https://marklernrebar.github.io/pergamon/?provider=sec&operation=filings.search#sources) by form and open the exact archive document. SEC requires a contact email. |

For direct lookups, the local planner shows the starting calls offline. Send the plan to `records` when you’re ready to fetch.

```sh
uv run --frozen pergamon plan EIN:13-1684331
uv run --frozen pergamon plan EIN:13-1684331 | uv run --frozen pergamon records -
```

Agents can reuse a returned `detail`, `related` or `next_call` without guessing an endpoint. [Try all 13 research topics](docs/agent-workflows.md) or [see the end-to-end results](docs/expanded-workflows.json).

## Connect an agent

With Pergamon connected, try *Search job descriptions for "HubSpot to Salesforce" on https://jobs.ashbyhq.com/docplanner. Quote the passage and link the posting.* The agent can call `plan` with the question, pass `workflow.research` to `research` for a preview, then run and save the returned snapshot. [See the exact exchange](docs/mcp.md#run-a-named-workflow).

Give your agent a [task-specific skill](docs/skills.md) for company verification, hiring, public spending, research papers, weather and more. With Node.js and Git installed, choose the guides you want.

```sh
npx skills add MarkLernReBar/pergamon
```

Skills guide the research. Connect the MCP server or install the CLI to fetch records. The CLI includes all 22 guides offline. Run `uv run --frozen pergamon skills pergamon-company` in a checkout to read one.

Open the checkout in a client that supports project [`.mcp.json`](.mcp.json) and enable Pergamon. For another working directory, use the [MCP setup guide](docs/mcp.md). Try this prompt.

> Find the Ford Foundation by EIN 13-1684331. Show the planned source, read the record and cite its URL. Keep any conflicting identifiers visible.

To enable plain-language research, start `uv run --frozen pergamon mcp --compact --ask` or append `"--ask"` to the client configuration. Read the [question skill](skills/pergamon-ask/SKILL.md) for paged results and exports.

By default the compact server exposes `plan`, `research`, `read_records`, `search_capabilities` and `execute`. The full server adds eight tools for schema inspection, catalog access and batch work. The [Claude Code plugin](plugins/pergamon/README.md) includes guided research commands.

For an application, run `uv run --frozen pergamon serve` and open the [local API docs](http://127.0.0.1:8000/docs). See the [HTTP examples](docs/reference.md#http-quick-start), [OpenAPI schema](docs/openapi.json) and [Docker Compose setup](docs/reference.md#run-with-docker-compose).

## Why run it yourself?

Run Pergamon on your own infrastructure without signing up, buying credits or providing a model key. You choose which sources to query and manage their credentials, rate limits and terms.

- **Control where queries go.** Inspect calls locally with `plan` or `--preview`. Fetching sends your query to the selected providers. Keep private data out of public searches.
- **Keep the original evidence.** Work with [17 shared record types](docs/primitives.md) or inspect the provider payload. [Read what each field proves](docs/evidence-contract.md). Preserve source URLs, timestamps and credit when sharing findings.
- **Extend the registry.** Add a JSON manifest for a simple REST API or a Python adapter for a more complex source. Both use the [same gateway](docs/architecture.md) for validation, caching and host restrictions.

## Coverage and verification

The [registry](docs/providers.md) is grouped by [data category](docs/categories.md) and contains **1,874 providers and 3,948 operations**. That includes **560 operations from 288 specialist providers** and **3,388 operations from 1,586 public data catalogs**. Every catalog offers dataset search. **901** also return rows, and [most can filter, sort and count them](scripts/acceptance/sales/README.md#filters-on-every-portal).

The [source explorer](https://marklernrebar.github.io/pergamon/#sources) and agent discovery show each operation’s latest [published sample](docs/operation-checks.md). Across checks from December 11–13, 2026, **1,915** operations returned publisher records, **three** read an imported archive, **one** listed local feeds and **five** required missing configuration. Each check covers a specific example on the date shown. See the [0.7 results](docs/benchmarks/0.7/README.md) for slow sources, failures and rechecks.

[Find a free alternative](https://marklernrebar.github.io/pergamon/#alternatives) to a service you know. See the exact request, what it can establish and where coverage stops. [Read the examples and live checks](docs/free-sources.md).

```sh
uv run --frozen pergamon plan 'alternative to Apollo' --inputs '{"query":"Microsoft Corporation","limit":3}'
```

The [task guide](https://marklernrebar.github.io/pergamon/coverage.html) maps 56 research tasks to 124 distinct operations. Public sources directly cover 27 tasks and cover part of 28. One remains unrated. The [0.6 evaluation](docs/benchmarks/0.6/README.md) separates new questions from replays, tests all eight workflows and reports every miss. Check the [publisher history](docs/quality-history.md) for the sample sizes behind the rankings.

In the [0.9 first trial](https://marklernrebar.github.io/pergamon/results.html), we asked agents to run Pergamon’s offline question check (`plan --ask`) before looking up each record. With that guidance available, agents selected the right record with all required fields in **98 of 100** cases and correctly handled **37 of 40** ambiguous or unsupported requests. The separate question interpreter answered **67 of 100** on its first run. These are measurements on one panel and a limited set of sources. The trial evaluated record selection, not generated prose. [Inspect the method, misses and replays](docs/benchmarks/0.9/README.md) or [explore the earlier panel](https://marklernrebar.github.io/pergamon/results.html?release=0.6).

On the [same questions after fixes](docs/benchmarks/0.9/README.md#replay-after-fixes), fresh agents matched 100 of 100 target records and handled 39 of 40 controls. The built-in interpreter scored 97 and 40 respectively. Neither made a publisher request on a control.

The [0.5 checks](docs/benchmarks/0.5/README.md) found a suitable tool in the first three suggestions for **27 of 30** new research tasks. Three first attempts on independently reworded questions scored **76, 89 and 85 out of 100**. The most recent replay scored 97 after fixes. Review the sources before relying on an answer. [Compare recorded runs](docs/comparison.md) or [inspect daily publisher checks](https://github.com/MarkLernReBar/pergamon/actions/workflows/provider-checks.yml).

For US companies, [import a filing snapshot](docs/public-filings.md) to search by ticker, read historical forms and retrieve XBRL figures offline. Current EDGAR requests need an operator contact. The independent snapshot reports its own coverage and dates.

To try alternate indexes for the same paper in order, stop after the first matching DOI.

```sh
uv run --frozen pergamon research papers 10.1038/nature12373 --provider crossref --provider europepmc --first-available
```

`--first-available` also works with `records`. Set `first_available: true` on research or record requests in HTTP and MCP. Preview still shows all candidates. The response retains earlier failures and marks a successful recovery as partial. Leave the flag off to compare sources.

The [0.4 evaluation](docs/benchmarks/0.4/README.md) checks answers, identity evidence and citations. Across three live runs, Pergamon answered **96, 96 and 95 of 100 familiar questions**. In an earlier [blind test with fresh wording](docs/benchmarks/0.4/first-attempts/confirmation.json), it answered **74 of 100** and handled **35 of 40** ambiguous or unsupported requests correctly. The evaluator blocked two attempted lookups. A real source can still describe the wrong subject.

Question mode is opt-in. Review the selected records and use `--preview` before sharing a query with publishers. The [five-tool server](docs/mcp.md#five-tool-mode) remains the compact default.

The [0.3 reliability report](docs/reliability.md) covers the earlier provider sweep, credential gaps, publisher outages and cache load. Public endpoints and quotas change. The [research inventory](research/README.md) is tracked separately.

[Previous expansion](docs/source-expansion.json) · [Discovery evaluation](docs/discovery-evaluation.json) · [Cache benchmarks](docs/benchmarks.md) · [Configuration](docs/reference.md#configuration) · [Agent index](docs/llms.txt)

## Contribute

Run `uv sync --locked --extra dev` and `make check` to get started. [Add a keyless JSON source with a manifest](docs/adding-a-provider.md#8-publish-the-example), [read the contribution guide](CONTRIBUTING.md), [request a provider](https://github.com/MarkLernReBar/pergamon/issues/new?template=provider.yml) or [report a bug](https://github.com/MarkLernReBar/pergamon/issues/new?template=bug.yml).

Pergamon code is available under [Apache 2.0](LICENSE). Upstream data retains its own terms. See [source attribution](docs/providers.md) and [asset credits](docs/assets/README.md).

<!-- mcp-name: io.github.MarkLernReBar/pergamon -->
