# Local setup and diagnostics

[Get started](../README.md#get-your-first-record) · [Connect an agent](mcp.md) · [Python client](python-client.md)

Pergamon ships two offline helpers: `doctor` checks an installed copy, and `setup` prints or applies the MCP server entry for one agent client. Neither contacts a publisher. Neither reports environment variable values, and an entry holds only the command path and arguments, so no API key or contact email is ever copied into a client configuration or a report.

## Diagnose the install

```console
$ pergamon doctor
```

The check runs locally in a few seconds and prints a JSON report:

- `version` and the running Python (3.11+).
- `executable`: the absolute installed `pergamon` on `PATH`. A path inside a temporary `uvx` cache is refused with install instructions, because such an entry would stop working after the cache is pruned.
- `launch`: runs `pergamon --version` as a subprocess.
- `counts`: registered providers, capabilities and publisher catalogs; `capabilities` also plans one plain lookup offline.
- `configured_providers` and `unconfigured[]`: adapters needing an optional setting name the missing `PERGAMON_*` variable in `reason`. Missing optional settings are warnings; `ok` stays `true` while the executable launches and the registry builds.

Install fixes reference stable locations, for example `uv tool install /absolute/path/to/checkout`.

## Set up an agent client

Preview prints the exact entry as JSON and writes nothing:

```console
$ pergamon setup cursor
$ pergamon setup claude
$ pergamon setup codex
```

`--apply` performs the write for the client you named:

| Client | Apply mechanism | Written location | Remove again with |
| --- | --- | --- | --- |
| `claude` | `claude mcp add --scope user pergamon -- <executable> mcp --compact` | Claude Code user scope | `claude mcp remove pergamon --scope user` |
| `codex` | `codex mcp add pergamon -- <executable> mcp --compact` | `[mcp_servers.pergamon]` in `~/.codex/config.toml` | `codex mcp remove pergamon` |
| `cursor` | Non-destructive merge into `~/.cursor/mcp.json` | `mcpServers.pergamon` in `~/.cursor/mcp.json` | delete the `pergamon` key |

Applying never overwrites an existing entry: a conflicting `pergamon` entry, an unreadable `mcp.json`, or a failing client command leaves every file untouched and the report explains why. Entries bind the installed absolute executable, never a temporary `uvx` path. When the client's own CLI is missing, the report says so and shows the manual entry instead of writing anything.

## Install the Claude plugin instead

The [plugin](../plugins/pergamon/README.md) adds the guides, commands and research agent along with the server. It needs uv and Git, and no separate Pergamon install. Choose the plugin or the `claude` entry above, so the same server does not load twice.

```text
/plugin install pergamon --marketplace MarkLernReBar/pergamon
```

## Manual entries

`claude` (project `.mcp.json` or a client that reads `mcpServers` JSON):

```json
{
  "mcpServers": {
    "pergamon": {
      "command": "/absolute/path/to/pergamon",
      "args": ["mcp", "--compact"]
    }
  }
}
```

`codex` (`~/.codex/config.toml`):

```toml
[mcp_servers.pergamon]
command = "/absolute/path/to/pergamon"
args = ["mcp", "--compact"]
```

`cursor` (`~/.cursor/mcp.json`, global; or `.cursor/mcp.json` in a project) uses the same JSON shape as `claude`.

Inside a trusted checkout you do not need any of this: the tracked [`.mcp.json`](../.mcp.json) starts the same compact server for project mode, and Claude Code offers it on opening the repository root.

## Verify the connection

Restart the client and check that the five compact tools appear (`plan`, `read_records`, `search_capabilities`, `research` and the skills resource). Plan `EIN:13-1684331`, send the returned calls to `read_records` and confirm the result identifies the Ford Foundation. See [connect an agent](mcp.md) for the full walkthrough.

The command syntaxes above were checked against the Claude Code, Codex and Cursor MCP documentation in December 2026.
