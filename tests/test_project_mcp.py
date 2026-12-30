"""Exercise the exact configuration that clients open from the checkout root."""

import json
import shutil
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@pytest.fixture
def checkout_server() -> StdioServerParameters:
    root = Path(__file__).resolve().parents[1]
    config = json.loads((root / ".mcp.json").read_text())["mcpServers"]["pergamon"]
    return StdioServerParameters(**config, cwd=root, env={"UV_OFFLINE": "1"})


@pytest.mark.skipif(not shutil.which("uv"), reason="The checkout launcher requires uv")
async def test_checkout_server_prepares_a_registry_read_without_network(checkout_server):
    async with (
        stdio_client(checkout_server) as (reader, writer),
        ClientSession(reader, writer) as client,
    ):
        await client.initialize()
        tools = (await client.list_tools()).tools
        assert {t.name for t in tools} == {
            "ask",
            "execute",
            "execute_batch",
            "plan",
            "probe_account",
            "read_records",
            "research",
            "search_capabilities",
        }
        assert all(t.annotations and t.annotations.readOnlyHint for t in tools)
        check = await client.call_tool(
            "plan", {"task": "Which charity holds 846213079?", "as_question": True}
        )
        assert not check.isError and check.structuredContent
        assert check.structuredContent["question_status"] == "clarify"
        assert not check.structuredContent["calls"]
        assert "register" in check.structuredContent["guidance"]
        plan = await client.call_tool("plan", {"task": "EIN:13-1684331"})
        assert not plan.isError and plan.structuredContent
        (call,) = plan.structuredContent["calls"]
        assert call["provider"] == "propublica-nonprofits"
        assert call["options"]["ein"] == "131684331"
        preview = await client.call_tool("read_records", {"calls": [call], "preview": True})
        assert not preview.isError and preview.structuredContent
        assert preview.structuredContent["sources"][0]["status"] == "ready"
