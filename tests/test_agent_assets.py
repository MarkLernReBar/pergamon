"""Validate the agent-facing assets: skills, plugin manifest, MCP config, and doc references.

Stdlib only. Reads files as text; no Pergamon imports so the test runs even before `uv sync`.
The MCP handshake test drives `scripts/verify_plugin_mcp.py` in a subprocess and skips when
Pergamon is not installed in the running interpreter.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SKILLS = {
    "pergamon": REPO / "skills" / "pergamon" / "SKILL.md",
    "pergamon-provider-builder": REPO / "skills" / "pergamon-provider-builder" / "SKILL.md",
}
PLUGIN = REPO / "plugins" / "pergamon"

FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def _read(path: Path) -> str:
    assert path.exists(), f"missing file: {path.relative_to(REPO)}"
    return path.read_text(encoding="utf-8")


def _frontmatter(text: str) -> dict[str, str]:
    match = FRONTMATTER.match(text)
    assert match is not None, "skill must start with YAML frontmatter"
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ": " in line:
            key, value = line.split(": ", 1)
            fields[key.strip()] = value.strip()
    return fields


def test_skill_frontmatter_name_and_description() -> None:
    for name, path in SKILLS.items():
        fields = _frontmatter(_read(path))
        assert fields.get("name") == name, f"{path}: frontmatter name must be {name!r}"
        description = fields.get("description", "")
        assert len(description) >= 40, f"{path}: description too short to trigger on"
        assert not description.endswith("\\"), f"{path}: description looks truncated"


def test_pergamon_skill_teaches_core_workflow() -> None:
    text = _read(SKILLS["pergamon"])
    for required in (
        "list_providers",
        "get_provider",
        "execute",
        "provenance",
        "source_urls",
        "cache_hit",
        "retryable",
        "invalid_options",
        "POST /v1/scrape",
    ):
        assert required in text, f"pergamon skill missing required reference: {required}"
    # Concrete examples must be present, not abstract instructions.
    assert "curl -s -X POST http://localhost:8000/v1/scrape" in text
    assert "uv run pergamon mcp" in text
    assert '"provider": "crossref"' in text


def test_pergamon_skill_keeps_planned_catalog_separate() -> None:
    text = _read(SKILLS["pergamon"])
    assert "research/data/provider_endpoint_plan.json" in text
    assert "not implemented" in text, (
        "pergamon skill must state the Alexandria research catalog is not implemented"
    )


def test_provider_builder_skill_references_real_files_and_commands() -> None:
    text = _read(SKILLS["pergamon-provider-builder"])
    for required in (
        "src/pergamon/providers/base.py",
        "src/pergamon/providers/factory.py",
        "src/pergamon/providers/crossref.py",
        "tests/conftest.py",
        "tests/providers/test_crossref.py",
        "docs/adding-a-provider.md",
        "docs/providers.md",
        "scripts/export_catalog.py",
        "SourceAdapter",
        "httpx.MockTransport",
        "call_adapter",
        "uv run python scripts/export_catalog.py",
        "uv run pytest",
        "research/data/provider_endpoint_plan.json",
    ):
        assert required in text, f"provider-builder skill missing reference: {required}"


def test_provider_builder_skill_documents_licensing_and_gateway() -> None:
    text = _read(SKILLS["pergamon-provider-builder"])
    for required in ("license", "HttpGateway", "SourceAdapter"):
        assert required.lower() in text.lower(), f"provider-builder skill must mention {required}"


def test_plugin_manifest_is_valid() -> None:
    manifest = json.loads(_read(PLUGIN / ".claude-plugin" / "plugin.json"))
    assert manifest["name"] == "pergamon"
    assert manifest["description"], "plugin manifest needs a description"
    assert re.match(r"^\d+\.\d+\.\d+$", manifest["version"]), "version must be semver"


def test_plugin_mcp_config_uses_plugin_relative_launcher() -> None:
    config = json.loads(_read(PLUGIN / ".mcp.json"))
    servers = config["mcpServers"]
    assert "pergamon" in servers, ".mcp.json must configure the pergamon server"
    server = servers["pergamon"]
    # The client's working directory is not the plugin's: resolve the launcher
    # from the plugin root that Claude Code substitutes, never from `.`.
    # `sh` runs it even when an uploaded plugin file loses its executable bit.
    assert server["command"] == "sh"
    assert server["args"] == ["${CLAUDE_PLUGIN_ROOT}/scripts/pergamon-mcp"]
    assert "cwd" not in server, "MCP config must not pin a working directory"
    # Paths stay relative: no absolute path baked into the shipped config.
    raw = _read(PLUGIN / ".mcp.json")
    assert not re.search(r'"/(?:Users|home)/', raw), "MCP config must not contain absolute paths"


def test_plugin_mcp_launcher_is_portable() -> None:
    launcher = PLUGIN / "scripts" / "pergamon-mcp"
    assert launcher.is_file(), "plugin needs scripts/pergamon-mcp"
    assert os.access(launcher, os.X_OK), "scripts/pergamon-mcp must be executable"
    subprocess.run(["sh", "-n", str(launcher)], check=True)
    text = _read(launcher)
    assert not re.search(r"/(?:Users|home)/", text), (
        "launcher must resolve paths from its own location, not from a fixed home directory"
    )
    for variable in (
        "PERGAMON_MCP_ENV",
        "PERGAMON_MCP_PYTHON",
        "CLAUDE_PLUGIN_DATA",
        "plugin_root/.venv/bin/pergamon",
        "uv run --project",
        "pyproject.toml",
    ):
        assert variable in text, f"launcher must handle {variable}"


def test_marketplace_offers_the_plugin() -> None:
    marketplace = json.loads(_read(REPO / ".claude-plugin" / "marketplace.json"))
    (entry,) = marketplace["plugins"]
    manifest = json.loads(_read(PLUGIN / ".claude-plugin" / "plugin.json"))
    assert entry["name"] == manifest["name"]
    assert (REPO / entry["source"]).resolve() == PLUGIN
    # plugin.json owns the version; a second copy here would drift.
    assert "version" not in entry
    assert (PLUGIN / manifest["icon"]).is_file()


def test_plugin_prompts_name_tools_as_an_installed_plugin_does() -> None:
    for path in [*(PLUGIN / "commands").glob("*.md"), *(PLUGIN / "agents").glob("*.md")]:
        names = re.findall(r"mcp__\w+", _read(path))
        assert names, f"{path.name}: names no Pergamon tools"
        for name in names:
            assert name.startswith("mcp__plugin_pergamon_pergamon__"), f"{path.name}: {name}"


def _launch_installed_copy(tmp_path: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    """Run the launcher from a copy with no checkout above it and a stand-in for uv."""
    plugin = tmp_path / "installed" / "pergamon"
    shutil.copytree(PLUGIN, plugin, ignore=shutil.ignore_patterns(".venv"))
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("uv", "git"):
        (tools / name).write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        (tools / name).chmod(0o755)
    return subprocess.run(
        [str(plugin / "scripts" / "pergamon-mcp")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={"PATH": f"{tools}:/usr/bin:/bin", "HOME": str(tmp_path), **extra},
        check=False,
    )


def test_installed_plugin_runs_the_pinned_source(tmp_path: Path) -> None:
    ref = _read(PLUGIN / "runtime-ref").strip()
    assert re.fullmatch(r"[0-9a-f]{40}", ref), "runtime-ref must be a full commit SHA"
    result = _launch_installed_copy(tmp_path)
    assert result.returncode == 0, result.stderr
    args = result.stdout.splitlines()
    assert args[:2] == ["tool", "run"]
    source = f"git+https://github.com/MarkLernReBar/pergamon@{ref}"
    assert args[args.index("--from") + 1] == f"pergamon[lakehouse] @ {source}"
    assert args[-3:] == ["pergamon", "mcp", "--compact"]


def test_installed_plugin_accepts_another_ref(tmp_path: Path) -> None:
    result = _launch_installed_copy(tmp_path, PERGAMON_MCP_REF="main")
    assert "git+https://github.com/MarkLernReBar/pergamon@main" in result.stdout


def test_plugin_installer_is_present_and_valid() -> None:
    installer = PLUGIN / "scripts" / "install-mcp-env.sh"
    assert installer.is_file(), "plugin needs scripts/install-mcp-env.sh"
    assert os.access(installer, os.X_OK), "scripts/install-mcp-env.sh must be executable"
    subprocess.run(["sh", "-n", str(installer)], check=True)
    assert not re.search(r"/(?:Users|home)/", _read(installer)), (
        "installer must not hardcode a home directory"
    )


def test_plugin_launcher_serves_mcp_from_an_unrelated_directory() -> None:
    if importlib.util.find_spec("pergamon") is None:
        import pytest

        pytest.skip("pergamon is not installed in this interpreter")
    verifier = REPO / "scripts" / "verify_plugin_mcp.py"
    assert verifier.is_file(), "scripts/verify_plugin_mcp.py is the end-to-end check"
    result = subprocess.run(
        [
            sys.executable,
            str(verifier),
            "--tools-only",
            "--plugin-dir",
            str(PLUGIN),
            "--timeout",
            "120",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        env={**os.environ, "PERGAMON_MCP_PYTHON": sys.executable},
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, f"verifier failed: {result.stderr[-2000:]}"
    evidence = json.loads(result.stdout)
    assert evidence["ok"] is True
    # The child really ran outside this checkout...
    assert evidence["cwd_has_pyproject"] is False
    assert evidence["configured_command"] == "sh ${CLAUDE_PLUGIN_ROOT}/scripts/pergamon-mcp"
    # ...and the MCP surface actually answered.
    assert evidence["checks"] == {
        "initialize": True,
        "tools_list": True,
        "tools_call": True,
    }
    assert set(evidence["tools"]["names"]) == {
        "ask",
        "execute",
        "execute_batch",
        "plan",
        "probe_account",
        "read_records",
        "research",
        "search_capabilities",
    }


def test_plugin_commands_and_agents_have_frontmatter() -> None:
    commands = sorted((PLUGIN / "commands").glob("*.md"))
    agents = sorted((PLUGIN / "agents").glob("*.md"))
    assert len(commands) >= 2, "plugin must ship at least two commands"
    assert len(agents) >= 1, "plugin must ship at least one agent"
    for path in commands + agents:
        fields = _frontmatter(_read(path))
        assert fields.get("description"), f"{path.name}: needs a frontmatter description"
        assert not fields.get("name") or re.match(r"^[a-z0-9-]+$", fields["name"]), (
            f"{path.name}: agent name must be kebab-case"
        )


def test_agent_prompt_has_valid_tools_and_name() -> None:
    fields = _frontmatter(_read(PLUGIN / "agents" / "pergamon-data-scout.md"))
    assert fields["name"] == "pergamon-data-scout"
    tools = fields["tools"].split(",")
    assert all(tool.strip() for tool in tools), "agent tools must be non-empty"


def test_no_placeholders_in_owned_assets() -> None:
    owned = [path for path in SKILLS.values()]
    owned += sorted(PLUGIN.rglob("*"))
    for path in owned:
        if not path.is_file() or path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
            continue
        text = _read(path)
        for marker in ("TODO", "FIXME", "XXX", "lorem", "placeholder"):
            assert marker not in text, f"{path.relative_to(REPO)} contains {marker!r}"
        assert "your-provider" not in text and "example.com" not in text, (
            f"{path.relative_to(REPO)} looks like it holds a placeholder"
        )


def test_owned_assets_do_not_claim_planned_providers_work() -> None:
    owned: list[Path] = list(PLUGIN.rglob("*.md"))
    for path in owned:
        text = _read(path)
        if "provider_endpoint_plan.json" in text:
            # Check paragraphs, not lines: the disclaimer may wrap.
            for block in text.split("\n\n"):
                if "provider_endpoint_plan.json" in block:
                    context = block.lower()
                    assert any(
                        hint in context for hint in ("planned", "not implemented", "(not")
                    ), (
                        f"{path.relative_to(REPO)} mentions the research catalog without "
                        f"marking it as not implemented: {block.strip()[:120]}"
                    )
