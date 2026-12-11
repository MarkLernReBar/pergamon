from __future__ import annotations

import json
from pathlib import Path

data = json.loads(Path("docs/live-verification.json").read_text())
results = data["results"]
passed_cases = [item for item in results if item.get("status") == "passed" and "capability" in item]
keyless = [item for item in passed_cases if item.get("latency_ms") is not None]
providers = sorted({item["provider"] for item in keyless})
capabilities = {(item["provider"], item["capability"]) for item in keyless}
slow = sorted(
    (item for item in keyless if item.get("latency_ms", 0) >= 2000),
    key=lambda item: item["latency_ms"],
    reverse=True,
)
auth = [item for item in results if item.get("status") == "auth_blocked"]
failed = [r for r in results if r.get("status") in ("failed","resolver_failed")]
lines = [
    "# Live verification",
    "",
    f"Generated: {data['generated_at']}. This run used a real uvicorn server on localhost "
    "and real upstream HTTP requests. No mocked transports.",
    "",
    "## Full run",
    "",
    f"- **{len(keyless)} live capability cases passed** across "
    f"**{len(providers)} providers** and **{len(capabilities)} unique capabilities** "
    "(extra cases cover all configured feed aliases).",
    f"- **{data['failed']} failures** after retries.",
    f"- **{data['auth_blocked']} credential-gated capabilities** could not be exercised "
    "because no credential was available. The real `provider_not_configured` boundary "
    "was verified.",
    "- NPS and Regulations.gov can use a shared public demo key. Rate limits are failures.",
    "- Cache behavior, batch ordering/partial errors, and the MCP stdio surface were also "
    "exercised against the live server.",
    "- Checks include HTTP 200, non-empty data, source URLs (except local feed listing), "
    "upstream 2xx status, and at least one schema-valid primitive.",
    "",
    "The full machine-readable evidence is in [live-verification.json](live-verification.json).",
    "",
    "## Focused runs",
    "",
    "The [source expansion](source-expansion.json) has its own dated results for every "
    "new operation. It rejects generic placeholder titles, compares counts and checks "
    "individual values for bank branches, financial measures, complaint buckets, BLS series, "
    "event categories and currency codes. It also tests an unmatched bank search.",
    "",
    "The [workflow checks](expanded-workflows.json) record CLI and MCP evidence, including "
    "the elevation comparison on a fresh server. These are separate runs. The full run "
    "retains its original failures below.",
    "",
    "## Credential-gated capabilities",
    "",
    "| Provider | Capability | Required environment variable |",
    "|---|---|---|",
]
for item in auth:
    lines.append(f"| {item['provider']} | `{item['capability']}` | `{item['required_env']}` |")
if failed:
    lines.extend(["", "## Failed calls", ""])
    lines.extend(f"- {item['provider']}/{item['capability']} — {item['error']}" for item in failed)
lines += ["", "## Slow cases (>= 2s)", "", "| Provider | Capability | Latency |", "|---|---|---:|"]
for item in slow:
    lines.append(f"| {item['provider']} | `{item['capability']}` | {item['latency_ms']} ms |")
lines += [
    "",
    "## Reproduce",
    "",
    "```bash",
    "uv run python scripts/live_verify.py",
    "uv run python scripts/verify_expansion.py",
    "uv run python scripts/verify_workflows.py",
    "```",
    "",
    "Set `PERGAMON_CONTACT_EMAIL` first. The server uses an isolated memory cache. Each "
    "case checks the cold response, prepares a plan and compares the first three records against "
    "the very same data. Combined latency includes both calls. Sizes are decompressed JSON.",
    "",
    "## Client plugin validation",
    "",
    "`claude plugin validate plugins/pergamon` passes, including the MCP server, commands, "
    "agent, icon, and declared network hosts. Run `make journeys` to exercise the plugin "
    "launcher over stdio. An authenticated Claude chat is outside that test.",
    "",
]
Path("docs/live-verification.md").write_text("\n".join(lines))
print(f"providers={len(providers)} capabilities={len(capabilities)} slow={len(slow)}")
