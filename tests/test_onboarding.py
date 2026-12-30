"""Offline tests for pergamon.onboarding.

Every test redirects HOME to a temporary directory, puts fake executables on a
temporary PATH and inspects only temporary files. Real client settings are
never read or written, and no test contacts a publisher.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from pergamon import __version__
from pergamon.onboarding import _launch_check, doctor, setup

FAKE_VERSION = f"pergamon {__version__} (fake)"
EXPECTED_ARGS = ["mcp", "--compact"]


def _fake_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A PATH-limited bin directory holding a fake pergamon that launches."""
    # Use distinct fixture paths for the persistent install and OS temp directory.
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path / "temporary"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home" / ".codex"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "pergamon"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then\n'
        f'  echo "{FAKE_VERSION}"\n'
        "fi\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return bin_dir


def _fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from pergamon.config import Settings

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setitem(
        Settings.model_config,
        "env_file",
        (home / ".config/pergamon/.env", ".env"),
    )
    return home


def _fake_cli(bin_dir: Path, name: str, log: Path, *, exit_code: int = 0) -> None:
    script = bin_dir / name
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"Path = {str(log)!r}\n"
        "open(Path, 'w').write(json.dumps(sys.argv[1:]))\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    script.chmod(0o755)


def test_doctor_reports_healthy_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = _fake_bin(tmp_path, monkeypatch)
    _fake_home(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PERGAMON_CONTACT_EMAIL", raising=False)

    report = doctor()

    assert report.ok is True
    assert report.version == __version__
    assert report.python == sys.version.split()[0]
    assert report.executable == str((bin_dir / "pergamon").resolve())
    assert report.counts is not None
    assert report.counts.providers > 0
    assert report.counts.capabilities >= report.counts.providers
    launch = next(check for check in report.checks if check.name == "launch")
    assert launch.ok is True
    assert FAKE_VERSION in launch.detail
    # Missing optional settings are warnings, not failures, and name variables only.
    unconfigured_ids = [item.provider for item in report.unconfigured]
    assert "sec" in unconfigured_ids
    for item in report.unconfigured:
        assert item.reason
        assert "PERGAMON_" in item.reason or "directory" in item.reason


def test_doctor_flags_missing_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "empty-bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    _fake_home(tmp_path, monkeypatch)

    report = doctor()

    assert report.ok is False
    assert report.executable is None
    failed = {check.name for check in report.checks if not check.ok}
    assert {"executable", "launch"} <= failed
    assert any("uv tool install" in instruction for instruction in report.instructions)


def test_doctor_flags_ephemeral_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_bin(tmp_path, monkeypatch)
    _fake_home(tmp_path, monkeypatch)
    import pergamon.onboarding as onboarding

    ephemeral = str(tmp_path / "uvx" / "bin" / "pergamon")
    monkeypatch.setattr(onboarding.shutil, "which", lambda name: ephemeral)

    report = doctor()

    assert report.ok is False
    assert report.executable is None
    failed = next(check for check in report.checks if check.name == "executable")
    assert "temporary" in failed.detail
    assert any("uv tool install" in instruction for instruction in report.instructions)


def test_launch_check_runs_a_real_subprocess() -> None:
    result = _launch_check(Path(sys.executable))

    assert result.ok is True
    assert "Python" in result.detail


def test_setup_preview_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = _fake_bin(tmp_path, monkeypatch)
    home = _fake_home(tmp_path, monkeypatch)
    executable = str((bin_dir / "pergamon").resolve())

    for client, method in (("claude", "cli"), ("codex", "cli"), ("cursor", "json_merge")):
        report = setup(client)

        assert report.ok is True, report.error
        assert report.applied is False
        assert report.method == method
        assert report.command == executable
        assert report.args == EXPECTED_ARGS
        assert executable in report.snippet
        assert list(home.rglob("*")) == [], f"{client} preview wrote to the home directory"

    claude = setup("claude")
    assert claude.apply_command == [
        "claude", "mcp", "add", "--scope", "user", "pergamon", "--", executable, *EXPECTED_ARGS,
    ]
    assert claude.config_path is None  # the claude CLI owns its own storage
    codex = setup("codex")
    assert codex.apply_command == [
        "codex", "mcp", "add", "pergamon", "--", executable, *EXPECTED_ARGS,
    ]
    assert codex.config_path == str(home / ".codex" / "config.toml")
    cursor = setup("cursor")
    assert cursor.config_path == str(home / ".cursor" / "mcp.json")
    assert cursor.apply_command is None


def test_setup_apply_claude_runs_the_client_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = _fake_bin(tmp_path, monkeypatch)
    _fake_home(tmp_path, monkeypatch)
    log = tmp_path / "claude-argv.json"
    _fake_cli(bin_dir, "claude", log)

    report = setup("claude", apply=True)

    assert report.ok is True, report.error
    assert report.applied is True
    assert report.method == "cli"
    assert json.loads(log.read_text()) == report.apply_command[1:]


def test_setup_apply_codex_runs_the_client_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = _fake_bin(tmp_path, monkeypatch)
    _fake_home(tmp_path, monkeypatch)
    log = tmp_path / "codex-argv.json"
    _fake_cli(bin_dir, "codex", log)

    report = setup("codex", apply=True)

    assert report.ok is True, report.error
    assert report.applied is True
    assert json.loads(log.read_text()) == report.apply_command[1:]


def test_setup_apply_reports_a_failing_client_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = _fake_bin(tmp_path, monkeypatch)
    _fake_home(tmp_path, monkeypatch)
    log = tmp_path / "claude-argv.json"
    _fake_cli(bin_dir, "claude", log, exit_code=3)

    report = setup("claude", apply=True)

    assert report.ok is False
    assert report.applied is False
    assert report.method == "manual"
    assert report.error is not None and "exited 3" in report.error
    assert report.instructions


def test_setup_apply_without_the_client_cli_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = _fake_bin(tmp_path, monkeypatch)
    # Only the fake pergamon is reachable: no claude, codex or cursor CLI.
    monkeypatch.setenv("PATH", str(bin_dir))
    home = _fake_home(tmp_path, monkeypatch)

    report = setup("claude", apply=True)

    assert report.ok is False
    assert report.applied is False
    assert report.method == "manual"
    assert report.error is not None and "not on PATH" in report.error
    assert list(home.rglob("*")) == []


def test_setup_apply_cursor_merges_and_preserves_other_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_bin(tmp_path, monkeypatch)
    home = _fake_home(tmp_path, monkeypatch)
    executable = str((tmp_path / "bin" / "pergamon").resolve())
    config = home / ".cursor" / "mcp.json"
    config.parent.mkdir()
    config.write_text(
        json.dumps({"mcpServers": {"other": {"command": "npx", "args": ["-y", "mcp-server"]}}}),
        encoding="utf-8",
    )

    report = setup("cursor", apply=True)

    assert report.ok is True, report.error
    assert report.applied is True
    saved = json.loads(config.read_text())
    assert saved["mcpServers"]["other"] == {"command": "npx", "args": ["-y", "mcp-server"]}
    assert saved["mcpServers"]["pergamon"] == {"command": executable, "args": EXPECTED_ARGS}

    again = setup("cursor", apply=True)

    assert again.ok is True
    assert again.applied is True
    assert again.detail is not None and "Already configured" in again.detail


def test_setup_apply_cursor_never_overwrites_a_different_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_bin(tmp_path, monkeypatch)
    home = _fake_home(tmp_path, monkeypatch)
    config = home / ".cursor" / "mcp.json"
    config.parent.mkdir()
    existing = {
        "mcpServers": {
            "pergamon": {
                "command": "/elsewhere/pergamon",
                "args": ["mcp"],
                "env": {"API_KEY": "sekret-existing"},
            }
        }
    }
    config.write_text(json.dumps(existing), encoding="utf-8")
    before = config.read_bytes()

    report = setup("cursor", apply=True)

    assert report.ok is False
    assert report.applied is False
    assert config.read_bytes() == before
    dumped = report.model_dump_json()
    assert "sekret-existing" not in dumped
    assert "/elsewhere/pergamon" in report.error


def test_setup_apply_cursor_refuses_corrupt_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_bin(tmp_path, monkeypatch)
    home = _fake_home(tmp_path, monkeypatch)
    config = home / ".cursor" / "mcp.json"
    config.parent.mkdir()
    config.write_text("{not json", encoding="utf-8")

    report = setup("cursor", apply=True)

    assert report.ok is False
    assert report.applied is False
    assert config.read_text() == "{not json"


def test_setup_rejects_unknown_clients() -> None:
    with pytest.raises(ValueError, match="claude, codex, cursor"):
        setup("warp")


def test_reports_never_contain_environment_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_bin(tmp_path, monkeypatch)
    _fake_home(tmp_path, monkeypatch)
    monkeypatch.setenv("PERGAMON_CONTACT_EMAIL", "sekret-contact")
    monkeypatch.setenv("PERGAMON_GITHUB_TOKEN", "sekret-token")

    doctor_dump = doctor().model_dump_json()
    setup_dump = setup("cursor").model_dump_json()

    assert "sekret-contact" not in doctor_dump
    assert "sekret-token" not in doctor_dump
    assert "sekret-contact" not in setup_dump
    assert "sekret-token" not in setup_dump


def test_setup_codex_preserves_other_configuration(tmp_path, monkeypatch):
    _fake_bin(tmp_path, monkeypatch)
    home = _fake_home(tmp_path, monkeypatch)
    monkeypatch.setenv("CODEX_HOME", str(home))
    config = home / "config.toml"
    config.write_text('[mcp_servers.pergamon]\ncommand = "/custom/pergamon"\n')
    before = config.read_bytes()
    report = setup("codex", apply=True)
    assert not report.ok and not report.applied and "already defines" in report.error
    assert config.read_bytes() == before

def test_unstable_path_under_system_temporary_directory(tmp_path, monkeypatch):
    from pergamon.onboarding import _ephemeral

    temp = tmp_path / "temporary"
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(temp))
    assert _ephemeral(temp / "bin" / "pergamon")
    assert not _ephemeral(tmp_path / "temporary-copy" / "bin" / "pergamon")
