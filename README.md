![Pergamon — Public data for AI agents](docs/assets/pergamon.webp)

[![CI](https://github.com/MarkLernReBar/pergamon/actions/workflows/ci.yml/badge.svg)](https://github.com/MarkLernReBar/pergamon/actions/workflows/ci.yml)
[![Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-102561.svg)](LICENSE)
[![Python 3.11 or later](https://img.shields.io/badge/Python-3.11%2B-102561.svg)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-5_read--only_tools-102561.svg)](docs/mcp.md#five-tool-mode)

**Pergamon is a self-hosted, open-source gateway to public data for AI agents.** Give your agent five tools to find a source, check a request, read records and follow the evidence. Run the same queries from a terminal or over HTTP.

**[Browse by task ↗](https://marklernrebar.github.io/pergamon/#tasks)** &nbsp; · &nbsp; [All 1,431 providers](https://marklernrebar.github.io/pergamon/#sources) &nbsp; · &nbsp; [Quick start](#get-your-first-record) &nbsp; · &nbsp; [Connect an agent](#connect-an-agent) &nbsp; · &nbsp; [16 agent skills](docs/skills.md) &nbsp; · &nbsp; [API reference](docs/reference.md) &nbsp; · &nbsp; [Contribute](CONTRIBUTING.md)

## Get your first record

With [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git installed, try a research question that trips up agents. **Do two search results mean two different papers?** This example needs no API key.

```sh
git clone https://github.com/MarkLernReBar/pergamon.git
cd pergamon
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

The local planner shows the exact call before anything leaves your machine. Send the plan to `records` when you’re ready to fetch.

```sh
uv run --frozen pergamon plan EIN:13-1684331
uv run --frozen pergamon plan EIN:13-1684331 | uv run --frozen pergamon records -
```

Agents can reuse a returned `detail`, `related` or `next_call` without guessing an endpoint. [Try all 13 research topics](docs/agent-workflows.md) or [see the end-to-end results](docs/expanded-workflows.json).

## Connect an agent

Give your agent a [task-specific skill](docs/skills.md) for company verification, hiring, public spending, research papers, weather and more. With Node.js and Git installed, choose the guides you want.

```sh
npx skills add MarkLernReBar/pergamon
```

Skills guide the research. Connect the MCP server or install the CLI to fetch records. The CLI includes all 16 guides offline. Run `uv run --frozen pergamon skills pergamon-company` in a checkout to read one.

Open the checkout in a client that supports project [`.mcp.json`](.mcp.json) and enable Pergamon. For another working directory, use the [MCP setup guide](docs/mcp.md). Try this prompt.

> Find the Ford Foundation by EIN 13-1684331. Show the planned source, read the record and cite its URL. Keep any conflicting identifiers visible.

The compact server exposes `plan`, `research`, `read_records`, `search_capabilities` and `execute`. The full server adds eight tools for schema inspection, catalog access and batch work. The [Claude Code plugin](plugins/pergamon/README.md) includes guided research commands.

For an application, run `uv run --frozen pergamon serve` and open the [local API docs](http://127.0.0.1:8000/docs). See the [HTTP examples](docs/reference.md#http-quick-start), [OpenAPI schema](docs/openapi.json) and [Docker Compose setup](docs/reference.md#run-with-docker-compose).

## Why run it yourself?

Run Pergamon on your own infrastructure without signing up, buying credits or providing a model key. You choose which sources to query and manage their credentials, rate limits and terms.

- **Control where queries go.** Inspect calls locally with `plan` or `--preview`. Fetching sends your query to the selected providers. Keep private data out of public searches.
- **Keep the original evidence.** Work with [17 shared record types](docs/primitives.md) or inspect the provider payload. Preserve source URLs, timestamps and credit when sharing findings.
- **Extend the registry.** Add a JSON manifest for a simple REST API or a Python adapter for a more complex source. Both use the [same gateway](docs/architecture.md) for validation, caching and host restrictions.

## Coverage and verification

The [registry](docs/providers.md) contains **1,431 providers and 1,865 operations**. That includes **164 specialist providers** and **1,267 public data catalogs**. Every catalog offers dataset search. **331** also support direct row queries.

[Find a free alternative](https://marklernrebar.github.io/pergamon/#alternatives) to a service you know. See the exact request, what it can establish and where coverage stops. [Read the examples and live checks](docs/free-sources.md).

```sh
uv run --frozen pergamon plan 'alternative to Apollo' --inputs '{"query":"Microsoft Corporation","limit":3}'
```

The December 12 expansion verified **1,665 new operations** against live upstreams. Across the [previous full run](docs/live-verification.md), [elevation check](docs/expanded-workflows.json), [park checks](docs/parks-checks.json) and [new sources](docs/free-sources.md), 1,862 operations have returned external records and one lists locally configured feeds. CourtListener and OpenStates still need credentials. Public endpoints and quotas can change. The [research inventory](research/README.md) is tracked separately.

[Read the reliability report](docs/reliability.md) for the repeat publisher checks, intermittent failures, real MCP answers and sustained cache load. The [skill examples](docs/skill-checks.json) cover 14 different workflows.

[Previous expansion](docs/source-expansion.json) · [Discovery evaluation](docs/discovery-evaluation.json) · [Cache benchmarks](docs/benchmarks.md) · [Configuration](docs/reference.md#configuration) · [Agent index](docs/llms.txt)

## Contribute

Run `uv sync --locked --extra dev` and `make check` to get started. [Contribute a source](CONTRIBUTING.md), [request a provider](https://github.com/MarkLernReBar/pergamon/issues/new?template=provider.yml) or [report a bug](https://github.com/MarkLernReBar/pergamon/issues/new?template=bug.yml).

Pergamon code is available under [Apache 2.0](LICENSE). Upstream data retains its own terms. See [source attribution](docs/providers.md) and [asset credits](docs/assets/README.md).
