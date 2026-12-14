"""Fail-closed, local-only remediation for relaypass doctor state checks."""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path
from typing import Any

from .core import RelayError
from .process import file_lock, get_process_born, pid_alive, same_born
from .store import JobStore, _atomic_write_json


def _entry(action: str, target: Path, status: str, **details: Any) -> dict[str, Any]:
    return {"action": action, "target": str(target), "status": status, **details}


def _skipped(action: str, target: Path, reason: str, **details: Any) -> dict[str, Any]:
    return _entry(action, target, "skipped", reason=reason, **details)


def _is_link_or_junction(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & reparse)


def _has_unsafe_ancestor(root: Path) -> bool:
    return any(_is_link_or_junction(path) for path in (root, *root.parents))


def _ensure_state_dir(store: JobStore, dry_run: bool, applied: list[Any], skipped: list[Any]) -> bool:
    root = store.root
    if _has_unsafe_ancestor(root) or (root.exists() and not root.is_dir()):
        skipped.append(_skipped("create_state_dir", root, "unsafe_path"))
        return False
    if root.is_dir():
        return True
    status = "would_apply" if dry_run else "applied"
    if dry_run:
        applied.append(_entry("create_state_dir", root, status))
        return False
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        skipped.append(_skipped("create_state_dir", root, "io_error", detail=str(exc)))
        return False
    applied.append(_entry("create_state_dir", root, status))
    return True


def slot_is_live(slot: Any) -> bool:
    if not isinstance(slot, dict):
        return False
    pid = slot.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or not pid_alive(pid):
        return False
    recorded_born = slot.get("born")
    current_born = get_process_born(pid)
    return recorded_born is None or current_born is None or same_born(recorded_born, current_born)


def _reset_corrupt_active(path: Path, dry_run: bool, applied: list[Any]) -> None:
    backup = path.with_name(f"{path.name}.corrupt.{time.time_ns()}")
    status = "would_apply" if dry_run else "applied"
    if not dry_run:
        os.replace(path, backup)
        _atomic_write_json(path, {})
    applied.append(_entry("reset_corrupt_active", path, status, backup=str(backup)))


def _prune_stale_slots(raw: dict[str, Any], path: Path, dry_run: bool, applied: list[Any]) -> None:
    dead = [job_id for job_id, slot in raw.items() if not slot_is_live(slot)]
    if not dead:
        return
    status = "would_apply" if dry_run else "applied"
    if not dry_run:
        live = {job_id: slot for job_id, slot in raw.items() if job_id not in dead}
        _atomic_write_json(path, live)
    applied.append(_entry("prune_stale_slots", path, status, removed_slots=sorted(dead)))


def _remediate_active_unlocked(store: JobStore, dry_run: bool, applied: list[Any], skipped: list[Any]) -> None:
    path = store.active_path
    if _is_link_or_junction(path):
        skipped.append(_skipped("prune_stale_slots", path, "unsafe_path"))
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except ValueError:
        _reset_corrupt_active(path, dry_run, applied)
        return
    if not isinstance(raw, dict):
        _reset_corrupt_active(path, dry_run, applied)
        return
    _prune_stale_slots(raw, path, dry_run, applied)


def _remediate_active(store: JobStore, dry_run: bool, applied: list[Any], skipped: list[Any]) -> None:
    path = store.active_path
    if _is_link_or_junction(path):
        skipped.append(_skipped("prune_stale_slots", path, "unsafe_path"))
        return
    if path.exists() and not path.is_file():
        skipped.append(_skipped("prune_stale_slots", path, "unsafe_path"))
        return
    if not path.exists():
        return
    try:
        with file_lock(store.lock_path):
            _remediate_active_unlocked(store, dry_run, applied, skipped)
    except (OSError, RelayError) as exc:
        skipped.append(_skipped("prune_stale_slots", path, "io_error", detail=str(exc)))


def _remediate_probe_cache(store: JobStore, dry_run: bool, applied: list[Any], skipped: list[Any]) -> None:
    path = store.root / "probe_cache.json"
    try:
        with file_lock(path.with_name(path.name + ".lock"), timeout=2.0):
            if _is_link_or_junction(path) or (path.exists() and not path.is_file()):
                skipped.append(_skipped("clear_corrupt_probe_cache", path, "unsafe_path"))
                return
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return
            except ValueError:
                raw = None
            if isinstance(raw, dict) and isinstance(raw.get("entries"), dict):
                return
            status = "would_apply" if dry_run else "applied"
            if not dry_run:
                path.unlink()
            applied.append(_entry("clear_corrupt_probe_cache", path, status))
    except (OSError, RelayError) as exc:
        skipped.append(_skipped("clear_corrupt_probe_cache", path, "io_error", detail=str(exc)))


def _remediate_stale_running(store: JobStore, dry_run: bool, applied: list[Any], skipped: list[Any]) -> None:
    if not store.jobs_dir.is_dir() or _is_link_or_junction(store.jobs_dir):
        return
    try:
        summary = store.reconcile_stale_jobs(persist=not dry_run)
    except (OSError, RelayError) as exc:
        skipped.append(_skipped("reconcile_stale_jobs", store.jobs_dir, "io_error", detail=str(exc)))
        return
    if summary["reconciled_count"] == 0:
        return
    status = "would_apply" if dry_run else "applied"
    applied.append(
        _entry(
            "reconcile_stale_jobs",
            store.jobs_dir,
            status,
            reconciled_jobs=[item["job_id"] for item in summary["reconciled"]],
        )
    )


def remediate_state(store: JobStore, *, dry_run: bool = False) -> dict[str, Any]:
    """Apply only provably safe repairs to the state directory and its JSON metadata."""
    applied: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if _ensure_state_dir(store, dry_run, applied, skipped):
        _remediate_active(store, dry_run, applied, skipped)
        _remediate_stale_running(store, dry_run, applied, skipped)
        _remediate_probe_cache(store, dry_run, applied, skipped)
    return {
        "dry_run": bool(dry_run),
        "applied": applied,
        "skipped": skipped,
        "changed": any(item["status"] == "applied" for item in applied),
    }
