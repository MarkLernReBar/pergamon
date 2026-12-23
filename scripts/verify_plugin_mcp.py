"""Exercise the shipped launcher from an unrelated working directory with an MCP client."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "pergamon"


async def verify(plugin: Path, cwd: Path, offline: bool) -> None:
    server = json.loads((plugin / ".mcp.json").read_text())["mcpServers"]["pergamon"]
    launch = [a.replace("${CLAUDE_PLUGIN_ROOT}", str(plugin)) for a in server["args"]]
    env = {
        k: v
        for k, v in os.environ.items()
        if k.startswith(("PERGAMON_MCP_", "CLAUDE_PLUGIN_"))
        or k in ("PATH", "HOME", "UV_CACHE_DIR", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE")
        or k == "GIT_SSL_CAINFO"
    }
    env["CLAUDE_PLUGIN_ROOT"] = str(plugin)
    params = StdioServerParameters(command=server["command"], args=launch, cwd=cwd, env=env)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        assert init.serverInfo.name == "Pergamon"
        names = sorted(t.name for t in (await session.list_tools()).tools)
        assert {"plan","research", "read_records", "search_capabilities", "execute"} <= set(names)
        result = await session.call_tool(
            "research",
            {
                "topic": "papers",
                "query": "10.1038/nature12373",
                "providers": ["crossref"],
                "preview": offline,
                "fresh": True,
            },
        )
        assert not result.isError
        body = result.structuredContent
        assert body and body["status"] == ("preview" if offline else "complete"), body
        source = body["sources"][0]
        if not offline:
            assert source["records"][0]["identifiers"]["doi"] == "10.1038/nature12373"
            assert source["provenance"]["source_urls"] and not source["provenance"]["cache_hit"]
        print(
            json.dumps(
                {
                    "ok": True,
                    "cwd_has_pyproject": (cwd / "pyproject.toml").exists(),
                    "configured_command": " ".join([server["command"], *server["args"]]),
                    "tools": {"names": names},
                    "checks": {"initialize": True, "tools_list": True, "tools_call": True},
                    "status": body["status"],
                    "records": body["record_count"],
                    "urls": source.get("provenance", {}).get("source_urls", []),
                }
            )
        )


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin-dir", type=Path, default=PLUGIN)
    parser.add_argument("--cwd", type=Path)
    parser.add_argument("--tools-only", action="store_true")
    parser.add_argument("--timeout", type=float, default=90)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        await asyncio.wait_for(
            verify(args.plugin_dir.resolve(), args.cwd or Path(directory), args.tools_only),
            timeout=args.timeout,
        )


if __name__ == "__main__":
    asyncio.run(main())
