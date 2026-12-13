"""Read and prune persisted flow checkpoints."""

from __future__ import annotations

import math
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .core import RelayError
from .events import load_flow_checkpoint, validate_flow_id
from .store import JobStore

SECONDS_PER_DAY = 86400.0


def _is_link_or_junction(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(is_junction is not None and is_junction())


def _flows_dir(store: JobStore) -> Path:
    path = store.root / "flows"
    if _is_link_or_junction(path):
        raise RelayError("unsafe_flow_path", f"Refusing to access linked flows directory: {path}")
    return path


def _checkpoint_entries(store: JobStore) -> tuple[list[tuple[Path, dict[str, Any]]], list[dict[str, str]]]:
    flows_dir = _flows_dir(store)
    checkpoints: list[tuple[Path, dict[str, Any]]] = []
    skipped: list[dict[str, str]] = []
    if not flows_dir.exists():
        return checkpoints, skipped
    try:
        entries = sorted(flows_dir.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        raise RelayError("flows_unreadable", f"Cannot list flow checkpoints at {flows_dir}: {exc}") from exc
    for entry in entries:
        flow_id = entry.name
        try:
            validate_flow_id(flow_id)
            if _is_link_or_junction(entry) or not entry.is_dir():
                raise RelayError("unsafe_flow_path", f"Not a regular flow checkpoint directory: {entry}")
            resolved = entry.resolve(strict=True)
            if resolved.parent != flows_dir.resolve(strict=True):
                raise RelayError("unsafe_flow_path", f"Flow checkpoint escapes {flows_dir}: {entry}")
            checkpoints.append((entry, load_flow_checkpoint(store.root, flow_id)))
        except RelayError as exc:
            skipped.append({"flow_id": flow_id, "reason": exc.message})
        except OSError as exc:
            skipped.append({"flow_id": flow_id, "reason": str(exc)})
    return checkpoints, skipped


def list_flows(store: JobStore, *, limit: int = 30) -> dict[str, Any]:
    checkpoints, skipped = _checkpoint_entries(store)
    checkpoints.sort(
        key=lambda item: (str(item[1].get("updated_at") or ""), str(item[1].get("flow_id") or "")),
        reverse=True,
    )
    flows = []
    for _path, checkpoint in checkpoints[:limit]:
        trace = checkpoint.get("trace")
        entries = trace if isinstance(trace, list) else []
        flows.append(
            {
                "flow_id": checkpoint.get("flow_id"),
                "cwd": checkpoint.get("cwd"),
                "created_at": checkpoint.get("created_at"),
                "updated_at": checkpoint.get("updated_at"),
                "completed_stages": len(checkpoint["completed_stages"]),
                "steps": len(entries),
                "all_gates_passed": all(isinstance(entry, dict) and bool(entry.get("gate_passed")) for entry in entries),
            }
        )
    return {"flows": flows, "skipped": skipped}


def show_flow(store: JobStore, flow_id: str) -> dict[str, Any]:
    validated = validate_flow_id(flow_id)
    flows_dir = _flows_dir(store)
    entry = flows_dir / validated
    if _is_link_or_junction(entry):
        raise RelayError("unsafe_flow_path", f"Refusing to access linked flow checkpoint: {entry}")
    if entry.exists() and entry.resolve(strict=True).parent != flows_dir.resolve(strict=True):
        raise RelayError("unsafe_flow_path", f"Flow checkpoint escapes {flows_dir}: {entry}")
    checkpoint = load_flow_checkpoint(store.root, validated)
    return {
        **checkpoint,
        "resume_hint": f'flow({checkpoint.get("cwd") or ""}, resume_from="{validated}")',
    }


def _checkpoint_timestamp(path: Path, checkpoint: dict[str, Any]) -> float:
    raw = checkpoint.get("updated_at") or checkpoint.get("created_at")
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            pass
        else:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
    return path.stat().st_mtime


def _validate_policy(keep_last: int | None, older_than_days: float | None) -> None:
    if keep_last is None and older_than_days is None:
        raise RelayError("invalid_args", "flows prune requires --keep-last or --older-than-days")
    if keep_last is not None and (isinstance(keep_last, bool) or not isinstance(keep_last, int) or keep_last < 0):
        raise RelayError("invalid_args", "keep_last must be an integer >= 0")
    if older_than_days is not None and (
        isinstance(older_than_days, bool)
        or not isinstance(older_than_days, (int, float))
        or not math.isfinite(older_than_days)
        or older_than_days < 0
    ):
        raise RelayError("invalid_args", "older_than_days must be a finite number >= 0")


def prune_flows(
    store: JobStore,
    *,
    keep_last: int | None = None,
    older_than_days: float | None = None,
    dry_run: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    _validate_policy(keep_last, older_than_days)
    moment = time.time() if now is None else float(now)
    checkpoints, _skipped = _checkpoint_entries(store)
    candidates = []
    for path, checkpoint in checkpoints:
        try:
            timestamp = _checkpoint_timestamp(path, checkpoint)
        except OSError:
            continue
        candidates.append((path.name, path, timestamp))
    candidates.sort(key=lambda item: (item[2], item[0]), reverse=True)

    doomed: set[str] = set()
    if keep_last is not None:
        doomed.update(flow_id for flow_id, _path, _timestamp in candidates[keep_last:])
    if older_than_days is not None:
        max_age = float(older_than_days) * SECONDS_PER_DAY
        doomed.update(flow_id for flow_id, _path, timestamp in candidates if moment - timestamp > max_age)

    selected = [(flow_id, path) for flow_id, path, _timestamp in candidates if flow_id in doomed]
    deleted: list[str] = []
    for flow_id, path in selected:
        if dry_run:
            continue
        if _is_link_or_junction(path) or path.resolve(strict=True).parent != _flows_dir(store).resolve(strict=True):
            raise RelayError("unsafe_flow_path", f"Refusing to delete unsafe flow checkpoint: {path}")
        shutil.rmtree(path)
        deleted.append(flow_id)
    result: dict[str, Any] = {
        "deleted": deleted,
        "kept": len(candidates) - len(selected),
        "dry_run": bool(dry_run),
    }
    if dry_run:
        result["would_delete"] = [flow_id for flow_id, _path in selected]
    return result
