"""Tests for project profile and MCP client setup generation."""

from __future__ import annotations

import json
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from relaypass.config import resolve_config
from relaypass.core import RelayError
from relaypass.init_cmd import (
    MCP_CLIENTS,
    build_mcp_client_config,
    build_starter_profile_toml,
    run_init,
)
from relaypass.store import JobStore

ProbeFn = Callable[..., dict[str, Any]]


@pytest.fixture
def store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "state")


def _probe_with(*available: str) -> ProbeFn:
    def probe(names: list[str] | None = None, *, binaries: dict[str, str] | None = None) -> dict[str, Any]:
        targets = names if names is not None else list(available)
        return {"backends": {name: {"available": name in available} for name in targets}}

    return probe


def test_starter_profile_parses_and_resolves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    content = build_starter_profile_toml(
        available_backends=["codex", "claude"],
        default_backend="codex",
        worktree=False,
    )
    parsed = tomllib.loads(content)

    assert parsed["defaults"] == {
        "max_concurrent": 4,
        "worktree": False,
        "allow_commit": False,
        "deny": [".env", "**/.env.*", "**/*.pem", "**/*.key"],
    }
    assert '# backend = "codex"' in content
    assert '# model = "<model>"' in content

    global_config = tmp_path / "global.toml"
    global_config.write_text("[defaults]\n", encoding="utf-8")
    monkeypatch.setenv("RELAYPASS_CONFIG", str(global_config))
    (tmp_path / ".relaypass.toml").write_text(content, encoding="utf-8")
    resolved = resolve_config(cwd=tmp_path)["resolved"]
    assert resolved["forbid_commit"] is True
    assert resolved["worktree"] is False
    assert resolved["max_concurrent"] == 4

    no_backends = build_starter_profile_toml(available_backends=[])
    assert '# backend = "<backend>"' in no_backends
    assert "worktree = true" in no_backends


def test_run_init_dry_run_detects_backends_and_writes_nothing(store: JobStore, tmp_path: Path) -> None:
    cwd = tmp_path / "project"
    cwd.mkdir()
    profile = cwd / ".relaypass.toml"
    profile.write_text("keep me\n", encoding="utf-8")

    result = run_init(store, cwd=cwd, probe_fn=_probe_with("codex", "claude"))

    assert result["dry_run"] is True
    assert result["detected_backends"] == ["claude", "codex"]
    assert result["profile_path"] == str(profile)
    assert result["would_write"] == [str(profile)]
    assert result["written_files"] == []
    assert result["existing_conflicts"] == [str(profile)]
    assert profile.read_text(encoding="utf-8") == "keep me\n"
    assert list(cwd.iterdir()) == [profile]


def test_dry_run_does_not_create_probe_cache(store: JobStore, tmp_path: Path) -> None:
    cwd = tmp_path / "project"
    cwd.mkdir()
    binary = tmp_path / "backend"
    binary.write_text("binary\n", encoding="utf-8")

    def probe(names: list[str] | None = None, *, binaries: dict[str, str] | None = None) -> dict[str, Any]:
        targets = names or ["codex"]
        return {"backends": {name: {"available": True, "binary": str(binary)} for name in targets}}

    result = run_init(store, cwd=cwd, probe_fn=probe)

    assert result["dry_run"] is True
    assert not (store.root / "probe_cache.json").exists()
    assert list(cwd.iterdir()) == []


def test_run_init_write_refuses_overwrite_and_honors_force(store: JobStore, tmp_path: Path) -> None:
    cwd = tmp_path / "project"
    cwd.mkdir()
    profile = cwd / ".relaypass.toml"

    created = run_init(store, cwd=cwd, write=True, use_cache=False, probe_fn=_probe_with("codex"))
    assert created["dry_run"] is False
    assert created["written_files"] == [str(profile)]
    assert created["would_write"] == []
    assert profile.read_text(encoding="utf-8") == created["profile_toml"]
    assert b"\r" not in profile.read_bytes()

    profile.write_text("do not overwrite\n", encoding="utf-8")
    with pytest.raises(RelayError) as exc_info:
        run_init(store, cwd=cwd, write=True, use_cache=False, probe_fn=_probe_with("codex"))
    assert exc_info.value.code == "file_exists"
    assert profile.read_text(encoding="utf-8") == "do not overwrite\n"

    replaced = run_init(
        store,
        cwd=cwd,
        write=True,
        force=True,
        use_cache=False,
        probe_fn=_probe_with("codex"),
    )
    assert replaced["existing_conflicts"] == [str(profile)]
    assert profile.read_text(encoding="utf-8") == replaced["profile_toml"]


def test_run_init_conflict_preflight_prevents_partial_writes(store: JobStore, tmp_path: Path) -> None:
    cwd = tmp_path / "project"
    cwd.mkdir()
    mcp_out = cwd / "mcp.json"
    mcp_out.write_text("existing\n", encoding="utf-8")

    with pytest.raises(RelayError) as exc_info:
        run_init(
            store,
            cwd=cwd,
            mcp_client="generic",
            mcp_out=mcp_out,
            write=True,
            use_cache=False,
            probe_fn=_probe_with(),
        )

    assert exc_info.value.code == "file_exists"
    assert not (cwd / ".relaypass.toml").exists()
    assert mcp_out.read_text(encoding="utf-8") == "existing\n"


@pytest.mark.parametrize(
    ("client", "hint"),
    [
        ("claude-desktop", "claude_desktop_config.json"),
        ("cursor", ".cursor/mcp.json"),
        ("generic", "stdio"),
    ],
)
def test_mcp_client_configs(client: str, hint: str, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    built = build_mcp_client_config(client, state_dir=state_dir, command="relaypass-test")

    assert built == {
        "config": {
            "mcpServers": {
                "relaypass": {
                    "command": "relaypass-test",
                    "args": ["mcp", "--state-dir", str(state_dir)],
                }
            }
        },
        "hint": hint,
    }
    assert build_mcp_client_config(client)["config"]["mcpServers"]["relaypass"]["args"] == ["mcp"]


def test_mcp_clients_write_only_to_explicit_or_cursor_paths(store: JobStore, tmp_path: Path) -> None:
    for client in MCP_CLIENTS:
        cwd = tmp_path / client
        cwd.mkdir()
        mcp_out = cwd / "client.json"
        result = run_init(
            store,
            cwd=cwd,
            mcp_client=client,
            mcp_out=mcp_out,
            write=True,
            use_cache=False,
            probe_fn=_probe_with(),
        )
        assert result["mcp"]["client"] == client
        assert result["mcp"]["path"] == str(mcp_out)
        assert json.loads(mcp_out.read_text(encoding="utf-8")) == result["mcp"]["config"]

    cursor_cwd = tmp_path / "cursor-default"
    cursor_cwd.mkdir()
    cursor = run_init(
        store,
        cwd=cursor_cwd,
        mcp_client="cursor",
        write=True,
        use_cache=False,
        probe_fn=_probe_with(),
    )
    cursor_path = cursor_cwd / ".cursor" / "mcp.json"
    assert cursor["mcp"]["path"] == str(cursor_path)
    assert cursor_path.is_file()


def test_claude_without_mcp_out_never_writes_to_home(
    store: JobStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cwd = tmp_path / "project"
    home = tmp_path / "home"
    cwd.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)

    result = run_init(
        store,
        cwd=cwd,
        mcp_client="claude-desktop",
        write=True,
        use_cache=False,
        probe_fn=_probe_with(),
    )

    assert result["mcp"]["path"] is None
    assert result["written_files"] == [str(cwd / ".relaypass.toml")]
    assert not home.exists()


def test_invalid_mcp_client_fails_closed() -> None:
    with pytest.raises(RelayError) as exc_info:
        build_mcp_client_config("unknown")
    assert exc_info.value.code == "invalid_args"


def test_run_init_refuses_symlink_target(store: JobStore, tmp_path: Path) -> None:
    cwd = tmp_path / "project"
    cwd.mkdir()
    destination = tmp_path / "destination.toml"
    destination.write_text("original\n", encoding="utf-8")
    profile = cwd / ".relaypass.toml"
    try:
        profile.symlink_to(destination)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")

    with pytest.raises(RelayError) as exc_info:
        run_init(
            store,
            cwd=cwd,
            write=True,
            force=True,
            use_cache=False,
            probe_fn=_probe_with(),
        )

    assert exc_info.value.code == "unsafe_path"
    assert destination.read_text(encoding="utf-8") == "original\n"
    assert profile.is_symlink()
