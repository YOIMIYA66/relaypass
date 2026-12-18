"""Flow-level shared git worktree helpers."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .core import RelayError
from .events import validate_flow_id
from .policy_worktree import create_worktree
from .store import JobStore

_sleep = time.sleep


def _flows_root(store: JobStore) -> Path:
    return (store.root / "flows").resolve()


def prepare_shared_worktree(
    store: JobStore,
    source_cwd: Path,
    flow_id: str,
    previous: dict[str, Any],
    *,
    attempts: int = 4,
) -> tuple[Path, str]:
    """Reuse or create the single detached worktree shared by every stage in a flow."""
    validate_flow_id(flow_id)
    raw_existing = previous.get("shared_worktree_path")
    if raw_existing:
        existing = Path(str(raw_existing)).resolve()
        owner_id = str(previous.get("flow_id") or flow_id)
        try:
            validate_flow_id(owner_id)
            owner_root = (_flows_root(store) / owner_id).resolve()
        except RelayError as exc:
            raise RelayError("flow_shared_worktree_invalid", f"Invalid checkpoint flow id: {owner_id}") from exc
        if not existing.is_dir() or existing == owner_root or not existing.is_relative_to(owner_root):
            raise RelayError(
                "flow_shared_worktree_invalid",
                f"Shared worktree path is missing or outside flow directory {owner_root}: {existing}",
            )
        return existing, str(previous.get("shared_worktree_base_head") or "")
    wt_path = (store.root / "flows" / flow_id / "worktree").resolve()
    info: dict[str, str] = {}
    for attempt in range(max(1, attempts)):
        try:
            info = create_worktree(source_cwd, wt_path)
            break
        except RelayError as exc:
            # Concurrent `git worktree add` can fail transiently before any state exists.
            if exc.code != "worktree_create_failed" or attempt + 1 >= attempts:
                raise
            _sleep(0.01 * (attempt + 1))
    return wt_path, str(info.get("head") or info.get("base_head") or "")


def shared_worktree_checkpoint_fields(
    enabled: bool,
    source_cwd: Path,
    wt_path: Path | None,
    base_head: str | None,
) -> dict[str, Any]:
    """Checkpoint metadata for a shared worktree flow, or an empty mapping when disabled."""
    if not enabled:
        return {}
    return {
        "shared_worktree": True,
        "source_cwd": str(source_cwd),
        "shared_worktree_path": str(wt_path) if wt_path else None,
        "shared_worktree_base_head": base_head,
    }
