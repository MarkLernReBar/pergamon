# Pergamon for Claude

Ask who is opening, bidding, hiring or switching software. Claude reads the public records and links every answer to its source.

## Install

You need [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git. In Claude Code 2.1.275 or later:

```text
/plugin install pergamon --marketplace MarkLernReBar/pergamon
```

On an earlier version, add the marketplace first.

```text
/plugin marketplace add MarkLernReBar/pergamon
/plugin install pergamon@pergamon
```

Restart Claude Code. The first start downloads Pergamon and its packages from GitHub and PyPI. If your connection is slow and the server times out, start once with `MCP_TIMEOUT=120000 claude`. There is no account to create, no credits to buy and no model key. A few publishers need their own key or a contact email. Pergamon names the missing setting when it matters.

## Try it

> How many trucks does Schneider National run, and is Ramp hiring in sales?

> Which New York warehouses are over 500,000 square feet, and who owns them?

> Who got a new restaurant license in Chicago this month? Does any operator have more than one?

> Which Texas schools asked for internet service last week, and who provides it now?

> Do any Docplanner job ads describe a move from HubSpot to Salesforce? Quote the passage.

Claude previews which publishers it will contact before it reads anything live. Searches go from your machine to those publishers, so keep private details out of a question.

## Free settings that unlock more

Put these in `~/.config/pergamon/.env`, one per line, then restart Claude Code. Do not paste a token into the chat.

| Setting | What it unlocks |
|---|---|
| `PERGAMON_SOCRATA_APP_TOKEN` | Lists by fleet size, such as *Ohio plumbers with 10 or more trucks*. [Get a free token](https://dev.socrata.com/docs/app-tokens) |
| `PERGAMON_SAM_API_KEY` | Small business certifications, and open federal bids as they are posted. Sign in at [sam.gov](https://sam.gov), open Account Details and copy the Public API Key. A personal key gets 10 requests a day |
| `PERGAMON_LAKEHOUSE_DIR` | A folder for files you import once, such as the [FAA aircraft register](../../skills/pergamon-sales-research/SKILL.md) |
| `PERGAMON_CONTACT_EMAIL` | Revenue, filings and executive changes of public companies. The SEC asks callers for a contact address |

## What you get

- **22 guides** in `skills/`, starting with [sales research](skills/pergamon-sales-research/SKILL.md) and [prospects](skills/pergamon-prospects/SKILL.md). [See them all](../../docs/skills.md).
- **The Pergamon MCP server**, declared in `.mcp.json`, with five tools to keep your context small and 1,847 providers and 3,881 operations.
- **Commands.** `/pergamon:pergamon-research` investigates a question, `/pergamon:pergamon-providers` finds a source and `/pergamon:pergamon-execute` runs one operation.
- **A research agent**, `pergamon-data-scout`, for longer lookups.

## Where it runs

The server runs on your computer and needs to reach the publishers. Claude Code on macOS and Linux is supported. A cloud session whose network blocks those sites will load the plugin and fail to read records. Windows needs a `.cmd` wrapper, which this plugin does not ship.

## How the server starts

`scripts/pergamon-mcp` tries these in order and stops at the first match.

| # | Source | Used when |
|---|---|---|
| 1 | `PERGAMON_MCP_ENV` | you point it at a venv prefix that already has `pergamon` |
| 2 | `PERGAMON_MCP_PYTHON` | you point it at an interpreter that can `import pergamon` |
| 3 | `${CLAUDE_PLUGIN_DATA}/pergamon-venv` | you ran the optional installer for an installed plugin |
| 4 | `<plugin root>/.venv` | you ran the installer outside Claude Code |
| 5 | nearest ancestor checkout with `pyproject.toml` naming `pergamon` | you load the plugin from a clone |
| 6 | the commit in `runtime-ref`, fetched by uv | everyone else, and the normal case after installing |

An installed plugin runs the exact commit in `runtime-ref`, so a new push to `main` cannot change it. Set `PERGAMON_MCP_REF=main` to follow the latest source. A launch never reads, syncs or installs into the caller's `pyproject.toml`.

To keep a separate runtime from a checkout or wheel, run the installer once.

```bash
plugins/pergamon/scripts/install-mcp-env.sh              # editable, from the checkout
plugins/pergamon/scripts/install-mcp-env.sh --source /path/to/pergamon.whl
```

A directory `--source` tracks the checkout. A wheel is a snapshot, so run the installer again to update it. Claude Code deletes `${CLAUDE_PLUGIN_DATA}` when you uninstall the plugin.

## Release a new version

1. Merge the source change to `main`.
2. Put that commit's full SHA in `runtime-ref`.
3. Raise `version` in `.claude-plugin/plugin.json`. Claude Code offers an update only when it changes.

Guides are copied from [`skills/`](../../skills). Edit them there and run `uv run python scripts/export_skills.py`.

## Verify

```bash
claude plugin validate .                        # marketplace
claude plugin validate plugins/pergamon         # plugin
uv run pytest tests/test_agent_assets.py        # assets, launcher and an MCP handshake
uv run python scripts/verify_plugin_mcp.py      # starts the server and makes one live Crossref read
```

Pass `--tools-only` to the last command for an offline check, or `--plugin-dir` to test an installed copy.

## Cursor and other clients

They do not substitute `${CLAUDE_PLUGIN_ROOT}`. Print a snippet with the full launcher path, or use [`pergamon setup`](../../docs/setup.md).

```bash
plugins/pergamon/scripts/install-mcp-env.sh --print-config
```

## Free alternatives and publisher catalogs

Claude Code reads up to 256 host declarations. The plugin manifest lists the specialist API and alternative example hosts. See [publisher-hosts.txt](publisher-hosts.txt) for the full set of 1,586 publisher hosts, generated by `make catalog`. The [manifest declarations](https://code.claude.com/docs/en/plugins/manifest-reference#fields) describe network use. Each publisher adapter restricts requests to its fixed host. Your network policy still determines which services are reachable.

Use `plan` with `alternative to Apollo` or another service name. Check `alternative.fit`, `value` and `missing`. Adjacent evidence cannot establish the original claim. Validate the user’s own inputs before calling `read_records`. A publisher catalog provides metadata. Follow a returned `detail` to read actual rows where supported. [Examples and coverage](https://github.com/MarkLernReBar/pergamon/blob/main/docs/free-sources.md).
