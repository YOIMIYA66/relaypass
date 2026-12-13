"""Project profile and MCP client configuration generation."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .core import RelayError
from .probe_cache import probe_backends_cached
from .runner import probe_backends
from .store import JobStore

MCP_CLIENTS = ("claude-desktop", "cursor", "generic")
_MCP_HINTS = {
    "claude-desktop": "claude_desktop_config.json",
    "cursor": ".cursor/mcp.json",
    "generic": "stdio",
}


def build_starter_profile_toml(
    *,
    available_backends: Sequence[str],
    default_backend: str | None = None,
    worktree: bool = True,
) -> str:
    """Build a valid project-local configuration with a commented review profile."""
    backends = list(available_backends)
    backend = default_backend if default_backend in backends else (backends[0] if backends else "<backend>")
    backend_toml = json.dumps(backend, ensure_ascii=False)
    worktree_toml = "true" if worktree else "false"
    return f"""# relaypass project configuration
[defaults]
max_concurrent = 4
worktree = {worktree_toml}
allow_commit = false
deny = [".env", "**/.env.*", "**/*.pem", "**/*.key"]

# Uncomment and customize this profile, replacing <model> with your model identifier.
# [profiles.review]
# backend = {backend_toml}
# model = "<model>"
# reviewer_backend = {backend_toml}
# reviewer_model = "<model>"
"""


def build_mcp_client_config(
    client: str,
    *,
    state_dir: Path | None = None,
    command: str = "relaypass",
) -> dict[str, Any]:
    """Build an MCP server configuration and its client-specific destination hint."""
    if client not in MCP_CLIENTS:
        raise RelayError("invalid_args", f"Unknown MCP client {client!r}; expected one of {', '.join(MCP_CLIENTS)}")
    args = ["mcp"] if state_dir is None else ["mcp", "--state-dir", str(state_dir)]
    return {
        "config": {"mcpServers": {"relaypass": {"command": command, "args": args}}},
        "hint": _MCP_HINTS[client],
    }


def _output_path(cwd: Path, path: Path) -> Path:
    expanded = path.expanduser()
    return expanded if expanded.is_absolute() else cwd / expanded


def _existing_targets(targets: Sequence[Path]) -> list[str]:
    return [str(path) for path in targets if path.exists() or path.is_symlink()]


def _is_link_or_junction(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(is_junction is not None and is_junction())


def _preflight_writes(targets: Sequence[Path], *, force: bool) -> None:
    linked: list[str] = []
    for target in targets:
        absolute = target.absolute()
        for path in (absolute, *absolute.parents):
            if _is_link_or_junction(path) and str(path) not in linked:
                linked.append(str(path))
    if linked:
        raise RelayError("unsafe_path", f"Refusing to write through linked path(s): {', '.join(linked)}")
    conflicts = _existing_targets(targets)
    if conflicts and not force:
        raise RelayError(
            "file_exists",
            f"Output file(s) already exist; use force to overwrite: {', '.join(conflicts)}",
            details={"existing_conflicts": conflicts},
        )


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _probe_available_backends(
    store: JobStore,
    *,
    use_cache: bool,
    write: bool,
    probe_fn: Callable[..., dict[str, Any]] | None,
) -> list[str]:
    probe = probe_fn or probe_backends
    if use_cache:
        result = probe_backends_cached(
            cache_path=store.root / "probe_cache.json" if write else None,
            use_cache=True,
            probe_fn=probe,
        )
    else:
        result = probe()
    backends = result["backends"]
    return sorted(name for name, details in backends.items() if details.get("available") is True)


def run_init(
    store: JobStore,
    *,
    cwd: Path,
    profile_out: Path | None = None,
    mcp_client: str | None = None,
    mcp_out: Path | None = None,
    write: bool = False,
    force: bool = False,
    use_cache: bool = True,
    probe_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Preview or write a starter project profile and optional MCP client configuration."""
    if mcp_out is not None and mcp_client is None:
        raise RelayError("invalid_args", "--mcp-out requires --mcp")
    profile_path = _output_path(cwd, profile_out or Path(".relaypass.toml"))
    mcp_block: dict[str, Any] | None = None
    mcp_path: Path | None = None
    if mcp_client is not None:
        mcp_block = {"client": mcp_client, **build_mcp_client_config(mcp_client, state_dir=store.root)}
        if mcp_out is not None:
            mcp_path = _output_path(cwd, mcp_out)
        elif mcp_client == "cursor":
            mcp_path = cwd / ".cursor" / "mcp.json"
        mcp_block["path"] = str(mcp_path) if mcp_path is not None else None
    if mcp_path is not None and os.path.normcase(str(profile_path.resolve())) == os.path.normcase(str(mcp_path.resolve())):
        raise RelayError("invalid_args", "profile_out and mcp_out cannot target the same file")

    targets = [profile_path] + ([mcp_path] if mcp_path is not None else [])
    existing_conflicts = _existing_targets(targets)
    if write:
        _preflight_writes(targets, force=force)

    detected_backends = _probe_available_backends(store, use_cache=use_cache, write=write, probe_fn=probe_fn)
    profile_toml = build_starter_profile_toml(available_backends=detected_backends)
    outputs: list[tuple[Path, str]] = [(profile_path, profile_toml)]
    if mcp_block is not None and mcp_path is not None:
        mcp_json = json.dumps(mcp_block["config"], indent=2, ensure_ascii=False) + "\n"
        outputs.append((mcp_path, mcp_json))
    if write:
        for path, content in outputs:
            _write_text(path, content)

    planned_paths = [str(path) for path in targets]
    result: dict[str, Any] = {
        "dry_run": not write,
        "detected_backends": detected_backends,
        "written_files": planned_paths if write else [],
        "would_write": [] if write else planned_paths,
        "existing_conflicts": existing_conflicts,
        "profile_path": str(profile_path),
        "profile_toml": profile_toml,
    }
    if mcp_block is not None:
        result["mcp"] = mcp_block
    return result
