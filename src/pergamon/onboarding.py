"""Offline diagnostics and agent-client setup for a local Pergamon install.

Everything in this module runs locally: doctor() never contacts a publisher,
setup() never reads or reports environment variable values, and no function
writes anywhere except the one client configuration file its report names.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from pergamon import __version__

if TYPE_CHECKING:
    from pergamon.registry import ProviderRegistry

SERVER_NAME = "pergamon"
SERVER_ARGS = ["mcp", "--compact"]
CLIENTS = ("claude", "codex", "cursor")
ClientName = Literal["claude", "codex", "cursor"]

_LAUNCH_TIMEOUT_SECONDS = 60
_APPLY_TIMEOUT_SECONDS = 120
_INSTALL_FIX = (
    "Install Pergamon into a stable location so the entry survives: from a checkout "
    "run `uv tool install /absolute/path/to/checkout`, or activate the checkout venv "
    "(`uv sync --frozen` then `.venv/bin` on PATH), then rerun."
)


class RegistryCounts(BaseModel):
    providers: int
    capabilities: int
    publisher_catalogs: int


class CheckResult(BaseModel):
    name: str
    ok: bool
    detail: str
    fix: str | None = None


class UnconfiguredProvider(BaseModel):
    provider: str
    reason: str


class DoctorReport(BaseModel):
    ok: bool
    version: str
    python: str
    executable: str | None = None
    counts: RegistryCounts | None = None
    configured_providers: int = 0
    unconfigured: list[UnconfiguredProvider] = Field(default_factory=list)
    checks: list[CheckResult] = Field(default_factory=list)
    instructions: list[str] = Field(default_factory=list)


class SetupReport(BaseModel):
    client: ClientName
    ok: bool
    applied: bool
    method: Literal["cli", "json_merge", "manual"]
    server_name: str = SERVER_NAME
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    config_path: str | None = None
    apply_command: list[str] | None = None
    snippet: str = ""
    instructions: list[str] = Field(default_factory=list)
    error: str | None = None
    detail: str | None = None


def _ephemeral(path: Path) -> bool:
    """True for uvx cache and temp installs that a later run may delete."""
    parts = path.parts
    for index, part in enumerate(parts[:-1]):
        if part == "uv" and parts[index + 1].startswith("archive"):
            return True
    if "uvx" in parts:
        return True
    return path.is_relative_to(Path(tempfile.gettempdir()).resolve())


def _resolve_executable() -> tuple[Path | None, str | None]:
    found = shutil.which(SERVER_NAME)
    if not found:
        return None, "No pergamon executable is on PATH."
    path = Path(found).resolve()
    if _ephemeral(path):
        return None, f"{path} sits in a temporary uvx or temp environment that may be deleted."
    if not os.access(path, os.X_OK):
        return None, f"{path} is not executable."
    return path, None


def _launch_check(path: Path) -> CheckResult:
    try:
        done = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=_LAUNCH_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CheckResult(
            name="launch",
            ok=False,
            detail=f"Could not run {SERVER_NAME} --version: {type(exc).__name__}: {exc}",
            fix="Run `pergamon --version` yourself; if it fails, "
            "reinstall with `uv sync --frozen`.",
        )
    output = (done.stdout + done.stderr).strip()
    if done.returncode != 0:
        return CheckResult(
            name="launch",
            ok=False,
            detail=f"{SERVER_NAME} --version exited {done.returncode}: {output[:200]}",
            fix="Reinstall the package (`uv sync --frozen`) and rerun the doctor.",
        )
    return CheckResult(name="launch", ok=True, detail=output[:200] or "exited 0")


def _collect_configured(
    registry: ProviderRegistry,
) -> tuple[int, list[UnconfiguredProvider]]:
    """Count adapters ready to serve and name the rest by their missing setting."""
    from pergamon.errors import ProviderNotConfigured

    configured = 0
    unconfigured: list[UnconfiguredProvider] = []
    for adapter in registry.all():
        try:
            adapter.check_configuration()
            configured += 1
        except ProviderNotConfigured as exc:
            unconfigured.append(
                UnconfiguredProvider(provider=adapter.provider_id, reason=exc.message)
            )
    return configured, unconfigured


def _registry_report() -> tuple[RegistryCounts, int, list[UnconfiguredProvider], list[CheckResult]]:
    """Build the installed registry offline and report counts plus configured adapters."""
    import asyncio

    from pergamon.config import Settings
    from pergamon.http import HttpGateway
    from pergamon.providers.factory import build_adapters
    from pergamon.registry import ProviderRegistry

    settings = Settings()
    http = HttpGateway(settings)
    try:
        registry = ProviderRegistry(build_adapters(settings, http))
        summaries = registry.summaries()
        counts = RegistryCounts(
            providers=len(summaries),
            capabilities=sum(len(summary.capabilities) for summary in summaries),
            publisher_catalogs=sum(summary.id.startswith("portal-") for summary in summaries),
        )
        configured, unconfigured = _collect_configured(registry)
        smoke = registry.search_capabilities("company", limit=1)
        checks = [
            CheckResult(
                name="registry",
                ok=True,
                detail=f"{counts.providers} providers, {counts.capabilities} capabilities, "
                f"{counts.publisher_catalogs} publisher catalogs.",
            ),
            CheckResult(
                name="capabilities",
                ok=bool(smoke),
                detail=f"search_capabilities returned {len(smoke)} match(es) for a plain "
                "company query.",
                fix=None if smoke else "The capability index is empty. Reinstall with "
                "`uv sync --frozen` and rerun.",
            ),
        ]
        return counts, configured, unconfigured, checks
    except Exception as exc:  # a diagnostic reports a broken install instead of raising
        return (
            RegistryCounts(providers=0, capabilities=0, publisher_catalogs=0),
            0,
            [],
            [CheckResult(
                name="registry",
                ok=False,
                detail=f"The registry failed to build: {type(exc).__name__}: {exc}",
                fix="Reinstall the package (`uv sync --frozen`) and rerun the doctor.",
            )],
        )
    finally:
        try:
            asyncio.run(http.close())
        except RuntimeError:
            pass  # called inside a running loop: the client closes with that loop


def doctor() -> DoctorReport:
    """Check the local install offline: executable, launch, registry and capabilities."""
    checks: list[CheckResult] = [
        CheckResult(
            name="python",
            ok=sys.version_info >= (3, 11),
            detail=f"Python {sys.version.split()[0]}; Pergamon {__version__} needs 3.11+.",
        )
    ]
    executable, problem = _resolve_executable()
    if executable is None:
        assert problem is not None
        checks.append(CheckResult(name="executable", ok=False, detail=problem, fix=_INSTALL_FIX))
        checks.append(CheckResult(
            name="launch", ok=False, detail="Skipped: no stable executable on PATH.",
            fix=_INSTALL_FIX,
        ))
    else:
        checks.append(CheckResult(name="executable", ok=True, detail=str(executable)))
        checks.append(_launch_check(executable))

    counts, configured, unconfigured, registry_checks = _registry_report()
    checks.extend(registry_checks)

    ok = all(check.ok for check in checks)
    instructions: list[str] = []
    if ok:
        if unconfigured:
            instructions.append(
                "Optional: set the PERGAMON_* variables named in unconfigured[].reason "
                "(see .env.example) to enable those providers; the rest already work."
            )
        instructions.append(
            "Run setup('claude'), setup('codex') or setup('cursor') to print the MCP "
            "server entry for an agent client, or `uv run pergamon mcp --compact` in "
            "the checkout for project mode."
        )
    else:
        failed = [check for check in checks if not check.ok and check.fix]
        instructions.extend(sorted({check.fix for check in failed if check.fix}))
    return DoctorReport(
        ok=ok,
        version=__version__,
        python=sys.version.split()[0],
        executable=str(executable) if executable else None,
        counts=counts,
        configured_providers=configured,
        unconfigured=unconfigured,
        checks=checks,
        instructions=instructions,
    )


def _snippet(client: ClientName, command: str) -> str:
    if client == "codex":
        return (
            f"[mcp_servers.{SERVER_NAME}]\n"
            f'command = "{command}"\n'
            f'args = ["{SERVER_ARGS[0]}", "{SERVER_ARGS[1]}"]\n'
        )
    entry = {"command": command, "args": list(SERVER_ARGS)}
    return json.dumps({"mcpServers": {SERVER_NAME: entry}}, indent=2)


def _manual_instructions(client: ClientName, config_hint: str) -> list[str]:
    return [
        f"Nothing was written. Add the snippet to {config_hint} yourself, then restart "
        "the client.",
        "Verify the five pergamon tools appear: plan, read_records, search_capabilities, "
        "research and the skills resource. Plan EIN:13-1684331 and cite the record "
        "(see docs/mcp.md).",
    ]


def _apply_via_cli(
    apply_command: list[str], label: str
) -> tuple[bool, str | None, str | None]:
    """Run the client's own add command. Returns (ok, error, detail)."""
    try:
        done = subprocess.run(
            apply_command,
            capture_output=True,
            text=True,
            timeout=_APPLY_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{label} failed to run: {type(exc).__name__}: {exc}", None
    if done.returncode != 0:
        return False, f"{label} exited {done.returncode}. Check the client configuration.", None
    return True, None, f"{label} succeeded."


def _cursor_config_path() -> Path:
    return Path.home() / ".cursor" / "mcp.json"


def _merge_cursor(path: Path, command: str) -> tuple[bool, str | None, str | None]:
    """Merge one server entry into mcp.json without touching anything else.

    Returns (ok, error, detail). A conflicting or unreadable existing file is
    never overwritten; env values in an existing entry are never echoed.
    """
    entry = {"command": command, "args": list(SERVER_ARGS)}
    if path.exists():
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return False, f"{path} is not readable JSON ({type(exc).__name__}); unchanged.", None
        if not isinstance(document, dict):
            return False, f"{path} does not hold a JSON object; unchanged.", None
        servers = document.get("mcpServers", {})
        if not isinstance(servers, dict):
            return False, f"'mcpServers' in {path} is not a JSON object; unchanged.", None
    else:
        document = {}
        servers = {}
    existing = servers.get(SERVER_NAME)
    if isinstance(existing, dict):
        args = existing.get("args")
        if existing.get("command") == command and isinstance(args, list) and args == SERVER_ARGS:
            return True, None, "Already configured with the same entry; file unchanged."
        current = existing.get("command")
        if isinstance(current, str) and Path(current).name == SERVER_NAME:
            return False, f"{path} already uses {current}. File unchanged.", None
    if SERVER_NAME in servers:
        return False, f"{path} already defines {SERVER_NAME}. File unchanged.", None
    servers[SERVER_NAME] = entry
    document["mcpServers"] = servers
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = (os.stat(path).st_mode & 0o777) if path.exists() else 0o600
    temporary = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp"
    )
    try:
        json.dump(document, temporary, indent=2)
        temporary.write("\n")
        temporary.close()
        os.chmod(temporary.name, mode)
        os.replace(temporary.name, path)
    except OSError:
        temporary.close()
        Path(temporary.name).unlink(missing_ok=True)
        raise
    return True, None, f"Wrote the {SERVER_NAME} entry to {path}."


def setup(client: str, *, apply: bool = False) -> SetupReport:
    """Print (default) or apply the MCP server entry for one supported agent client.

    Preview performs no writes. apply=True uses the client's own add command for
    claude and codex, and a non-destructive merge into ~/.cursor/mcp.json for
    cursor. The entry always points at the installed absolute pergamon
    executable, never at a temporary uvx path, and never carries secrets.
    """
    if client not in CLIENTS:
        raise ValueError(f"Unknown client {client!r}. Use one of: {', '.join(CLIENTS)}.")
    name: ClientName = client  # type: ignore[assignment]
    executable, problem = _resolve_executable()
    if executable is None:
        assert problem is not None
        return SetupReport(
            client=name,
            ok=False,
            applied=False,
            method="manual",
            error=problem,
            snippet="",
            instructions=[_INSTALL_FIX],
        )

    config_hint = {
        "claude": "the project .mcp.json in a checkout, or Claude Code user scope",
        "codex": "~/.codex/config.toml",
        "cursor": "~/.cursor/mcp.json",
    }[name]
    apply_command: list[str] | None = None
    config_path: str | None = None
    if name == "claude":
        apply_command = ["claude", "mcp", "add", "--scope", "user", SERVER_NAME,
                         "--", str(executable), *SERVER_ARGS]
    elif name == "codex":
        apply_command = ["codex", "mcp", "add", SERVER_NAME, "--", str(executable), *SERVER_ARGS]
        root = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        config_path = str(root / "config.toml")
    else:
        config_path = str(_cursor_config_path())

    report = SetupReport(
        client=name,
        ok=True,
        applied=False,
        method="cli" if apply_command else "json_merge",
        command=str(executable),
        args=list(SERVER_ARGS),
        config_path=config_path,
        apply_command=apply_command,
        snippet=_snippet(name, str(executable)),
    )

    launch = _launch_check(executable)
    if not launch.ok:
        report.ok = False
        report.method = "manual"
        report.error = f"The executable did not launch cleanly: {launch.detail}"
        report.instructions = [launch.fix or _INSTALL_FIX, *report.instructions]
        return report

    if name == "claude":
        report.instructions = [
            "Preview printed the exact entry. `pergamon setup claude --apply` runs "
            "`claude mcp add` at user scope so the server is available in every project; "
            "remove it later with `claude mcp remove pergamon --scope user`.",
            *_manual_instructions(name, "the project .mcp.json"),
        ]
    elif name == "codex":
        report.instructions = [
            "Preview printed the exact entry. `pergamon setup codex --apply` runs "
            "`codex mcp add`, which writes [mcp_servers.pergamon] to ~/.codex/config.toml; "
            "remove it later with `codex mcp remove pergamon`.",
            *_manual_instructions(name, config_hint),
        ]
    else:
        report.instructions = [
            "Preview printed the exact entry. `pergamon setup cursor --apply` merges it "
            "into ~/.cursor/mcp.json and keeps every other entry; remove it later by "
            "deleting the pergamon key.",
            *_manual_instructions(name, config_hint),
        ]

    if not apply:
        return report

    if name == "cursor":
        ok, error, detail = _merge_cursor(_cursor_config_path(), str(executable))
        report.ok = ok
        report.applied = ok
        report.error = error
        report.detail = detail
        if not ok:
            report.method = "manual"
        return report

    if name == "codex":
        root = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        path = root / "config.toml"
        try:
            installed = tomllib.loads(path.read_text("utf-8")) if path.exists() else {}
        except (OSError, ValueError):
            report.ok = False
            report.error = f"Cannot read {path}. File unchanged."
            return report
        if SERVER_NAME in installed.get("mcp_servers", {}):
            report.ok = False
            report.error = f"{path} already defines {SERVER_NAME}. File unchanged."
            return report
    cli = shutil.which(name)
    if cli is None:
        report.ok = False
        report.method = "manual"
        report.error = f"The {name} command is not on PATH, so nothing was written."
        return report
    assert apply_command is not None
    ok, error, detail = _apply_via_cli(apply_command, f"{name} mcp add")
    report.ok = ok
    report.applied = ok
    report.error = error
    report.detail = detail
    if not ok:
        report.method = "manual"
    return report
