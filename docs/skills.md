# Give an agent a research workflow

A skill tells the agent **which record to open, which fields to check, and what the evidence can establish**. Pergamon supplies the tools. Use a skill with either the [MCP server](mcp.md) or the command line.

> Verify Microsoft's legal identity using LEI INR2EJN1ERAN0W5ZP974. Cite the register and the headquarters address. Can this record establish whether Microsoft has overseas branches?

A good answer identifies the company and jurisdiction, distinguishes its headquarters from its registered address, and leaves branch coverage unresolved. An empty list of follow-up calls gives no information about branches.

## Install only what you need

For an agent that supports the [skills installer](https://github.com/vercel-labs/skills), run the following from your project with Node.js and Git available. Omit the last two arguments to choose from all 22 guides.

```sh
npx skills add MarkLernReBar/pergamon --skill pergamon-company
```

For Claude Code the [plugin](../plugins/pergamon/README.md) includes all the guides. Install it with `/plugin install pergamon --marketplace MarkLernReBar/pergamon`. If you already have a Pergamon MCP connection, read the resource `pergamon://skills` and open the returned URI for a task. Both server modes expose the same directory. The compact server has five tools by default. Enable a sixth with `pergamon mcp --compact --ask`.

Installing a guide alone does not start a data connection. For a standalone CLI with [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git, install the gateway and try a lookup.

```sh
uv tool install git+https://github.com/MarkLernReBar/pergamon.git
pergamon skills
pergamon skills pergamon-company
pergamon plan LEI:INR2EJN1ERAN0W5ZP974 | pergamon records -
```

From a clone, prefix each `pergamon` command with `uv run --frozen`. Listing skills, reading them and planning work offline. The last command sends the LEI to GLEIF. Add `--preview` to `records` to validate locally. HTTP clients can fetch `GET /v1/skills` and `GET /v1/skills/pergamon-company`.

## Choose by question

| When you need to… | Open this guide |
| --- | --- |
| Answer a question, export a cited table and compare a refresh | [Ask](../skills/pergamon-ask/SKILL.md) |
| Find a company's trucks, building size, revenue, funding, software or open roles, or list companies by them | [Sales research](../skills/pergamon-sales-research/SKILL.md) |
| Find out who is opening, bidding or switching software | [Prospects](../skills/pergamon-prospects/SKILL.md) |
| Pick an operation, inspect inputs or recover from a partial result | [Pergamon](../skills/pergamon/SKILL.md) |
| Check which parts of a paid service a public source covers | [Alternatives](../skills/pergamon-alternatives/SKILL.md) |
| Distinguish a parent company from a subsidiary | [Company](../skills/pergamon-company/SKILL.md) |
| Separate an operator from its licensed premises | [Local business](../skills/pergamon-local-business/SKILL.md) |
| Verify a US nonprofit or UK charity | [Nonprofit](../skills/pergamon-nonprofit/SKILL.md) |
| Resolve a bank, branch or quarterly filing | [Bank](../skills/pergamon-bank/SKILL.md) |
| Verify a public vacancy | [Hiring](../skills/pergamon-hiring/SKILL.md) |
| Screen procurement notices and closing dates | [Procurement](../skills/pergamon-procurement/SKILL.md) |
| Match a federal award to its recipient | [Public spending](../skills/pergamon-public-spending/SKILL.md) |
| Compare economic values with dates, units and denominators | [Economic series](../skills/pergamon-economic-series/SKILL.md) |
| Find a government dataset and read rows where supported | [Open data](../skills/pergamon-open-data/SKILL.md) |
| Go from a postal code to a weather reading | [Local weather](../skills/pergamon-local-weather/SKILL.md) |
| Date a public announcement and link the original | [News](../skills/pergamon-news/SKILL.md) |
| Check one publication across multiple indexes | [Paper](../skills/pergamon-paper/SKILL.md) |
| Identify a specific artwork, book or archive item | [Collections](../skills/pergamon-collections/SKILL.md) |
| Find research datasets, repository records, structures or STAC collections | [Research data](../skills/pergamon-research-data/SKILL.md) |
| Find licensing, screening or property-risk records for a revenue workflow | [Money workflows](../skills/pergamon-money-workflows/SKILL.md) |
| Add a new source to the gateway | [Provider builder](../skills/pergamon-provider-builder/SKILL.md) |

## Carry the result forward

The same request object works with HTTP `POST /v1/records`, MCP `read_records` and the CLI. The CLI also accepts a whole plan, an array of calls or a single call.

```sh
pergamon records '{"calls":[{"provider":"artic","capability":"artworks.get","options":{"artwork_id":16568}}],"limit":1}'
```

Read `sources[].records[]` and each source's provenance. A successful preview only checks the request. If the response is partial, keep the successful records, check the error and honor any `retry_after_seconds` before using `--follow retry`. Do not treat a missing record, truncated list or failed lookup as proof of absence.

[See the live checks and their limits](reliability.md) · [Edit the canonical skills](../skills/) and run `make catalog` to rebuild the plugin and packaged copies.
