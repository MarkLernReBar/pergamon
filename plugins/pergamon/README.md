# Pergamon plugin

Companion plugin for the [Pergamon](../../) data gateway. Bundles the MCP server config and
helper commands; it adds no data providers of its own.

Run `/pergamon-research` with a public question, for example “Which indexes contain DOI 10.1038/nature12373?” The scout follows the returned identifiers and keeps source attribution. Use `/pergamon-providers` to inspect a tool and `/pergamon-execute` for a specific operation.

Use `plan` for an identifier or a public task. The server also exposes the `pergamon://topics` resource, per-provider schemas and a `compare_sources` prompt. [See worked examples](../../docs/agent-workflows.md).

## Contents

- `skills/` includes the [17 workflow guides](../../docs/skills.md) also served at `pergamon://skills`.
- `.mcp.json` — declares the `pergamon` MCP stdio server as
  `${CLAUDE_PLUGIN_ROOT}/scripts/pergamon-mcp`, so the server is resolved from the plugin directory
  rather than from the directory the client happens to be in.
- `scripts/pergamon-mcp` — the launcher that finds a Pergamon runtime and execs `pergamon mcp`.
- `scripts/install-mcp-env.sh` — one-time installer for the runtime the launcher uses.
- `.claude-plugin/plugin.json` — plugin manifest.
- `commands/` — slash commands for provider discovery and capability execution.
- `agents/` — a research subagent that uses Pergamon for evidence-backed lookups.

## Setup

Inside the Pergamon checkout nothing needs installing: the launcher walks up from its own
location to the checkout and runs `uv run --project <checkout> pergamon mcp`. Your working
directory is irrelevant, so the same plugin works from any project you open in the client. A
first launch in a fresh checkout may sync dependencies (a `uv sync --extra dev` there avoids
the slow start and any client startup timeout).

For a plugin copy that is *not* inside a checkout — a copied plugin folder, or an installed
plugin directory that the client manages — install a runtime once:

```bash
plugins/pergamon/scripts/install-mcp-env.sh              # venv + pergamon, editable from the checkout
plugins/pergamon/scripts/install-mcp-env.sh --source /path/to/pergamon.whl   # or from a wheel
```

The installer defaults to `${CLAUDE_PLUGIN_DATA}/pergamon-venv` when Claude Code provides that
variable (the per-plugin data directory that survives plugin updates) and to
`plugins/pergamon/.venv` otherwise. Both locations are discovered automatically; no path is
written into the plugin.

The server itself still runs from source with the existing command, unchanged:

```bash
uv sync --extra dev   # once, in the checkout
uv run pergamon mcp   # from the checkout root
```

### Runtime resolution order

`scripts/pergamon-mcp` tries these in order and stops at the first match:

| # | Source | Used when |
|---|---|---|
| 1 | `PERGAMON_MCP_ENV` | you point it at a venv prefix that already has `pergamon` |
| 2 | `PERGAMON_MCP_PYTHON` | you point it at an interpreter that can `import pergamon` |
| 3 | `${CLAUDE_PLUGIN_DATA}/pergamon-venv` | Claude Code installed plugin (survives updates) |
| 4 | `<plugin root>/.venv` | installer default outside Claude Code |
| 5 | nearest ancestor checkout with `pyproject.toml` naming `pergamon` | this repo, also `uv run --project`, which syncs the environment |

If none matches, it exits with the installer command instead of starting against whatever
project the client was launched from. A launch never reads, syncs, or installs into the caller's
`pyproject.toml`.

### Clients that do not substitute plugin variables

Claude Code substitutes `${CLAUDE_PLUGIN_ROOT}` in the `command`, `args`, and `env` of a plugin
MCP server, and exports the variable to the process. Cursor and other clients do not, so point
their own MCP settings at the absolute launcher path instead:

```bash
plugins/pergamon/scripts/install-mcp-env.sh --print-config
```

That prints an `.mcp.json` snippet with the launcher path filled in. It is client configuration,
not plugin source — the plugin files stay path-free.

This plugin is local-only: it is not published to any marketplace, no marketplace reference
should be added here, and Pergamon is not on PyPI, so `--source` is required when installing
from outside a checkout.

## Verify

```bash
uv run pytest tests/test_agent_assets.py        # assets, launcher, MCP handshake from a temp cwd
uv run pergamon providers                       # CLI sanity check of the registry
uv run python scripts/verify_plugin_mcp.py      # end-to-end: initialize, list, execute
claude plugin validate plugins/pergamon         # official plugin validation, where the CLI exists
```

`scripts/verify_plugin_mcp.py` reads this plugin's `.mcp.json`, substitutes the documented plugin
variables, and starts the server from a fresh temporary directory that has no `pyproject.toml`.
It then performs a real MCP stdio handshake (`initialize`, `notifications/initialized`,
`tools/list`) and executes one live Crossref capability, printing the evidence as JSON. Pass
`--tools-only` for an offline handshake check, `--plugin-dir` to test an installed plugin copy,
or set `CLAUDE_PLUGIN_DATA` in the environment to exercise the installed-runtime path.

## Limits

- The launcher is a POSIX `sh` script: macOS and Linux. Windows clients need a `.cmd` wrapper,
  which this plugin does not ship.
- Verification covers the documented substitution contract and a real MCP stdio session from an
  unrelated directory. It does not cover a live Claude Code session loading the plugin from its
  plugin directory: that needs an authenticated session and an install outside this repository.
- A directory `--source` installs editable, so it tracks the checkout; a wheel install is a
  snapshot and needs `install-mcp-env.sh` re-run to pick up changes.
- Claude Code deletes `${CLAUDE_PLUGIN_DATA}` when the plugin is uninstalled from its last
  location, so the installed runtime goes with it and the installer has to run again.
- The launcher works from the plugin directory or its own checkout. Export required
  `PERGAMON_*` settings to the server process. It ignores an unrelated project's `.env`.

The authoritative provider list is generated into `docs/providers.md` (1,434 providers). `GET /v1/primitives` exposes the shared primitive schema, and `GET /v1/catalog` exposes all 1,100 research entries with explicit status. The wider research
catalog in `research/data/provider_endpoint_plan.json` (1,100 entries) contains
planned, not implemented, sources.

## Free alternatives and publisher catalogs

Claude Code reads up to 256 host declarations. The plugin manifest lists the specialist API and alternative example hosts. See [publisher-hosts.txt](publisher-hosts.txt) for the full set of 1,267 publisher hosts, generated by `make catalog`. The [manifest declarations](https://code.claude.com/docs/en/plugins/manifest-reference#fields) describe network use. Each publisher adapter restricts requests to its fixed host. Your network policy still determines which services are reachable.

Use `plan` with `alternative to Apollo` or another service name. Check `alternative.fit`, `value` and `missing`. Adjacent evidence cannot establish the original claim. Validate the user’s own inputs before calling `read_records`. A publisher catalog provides metadata. Follow a returned `detail` to read actual rows where supported. [Examples and coverage](https://github.com/MarkLernReBar/pergamon/blob/main/docs/free-sources.md).
