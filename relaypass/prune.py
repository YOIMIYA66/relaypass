"""Fail-closed garbage collection for relaypass job directories.

Deletion is opt-in per directory: a job is only removed when it is provably idle (no active
slot, no live worktree, no running/cancelling state) and the retention policy marks it.
Any uncertainty (unreadable `active.json`, half-written `job.json`, symlinks) protects data.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import stat
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .core import RelayError
from .process import file_lock
from .store import JobStore

DEFAULT_KEEP_LAST = 20
DEFAULT_OLDER_THAN_DAYS = 7.0
RECENT_UNREADABLE_SECONDS = 600.0
SECONDS_PER_DAY = 86400.0
RUNNING_STATES = frozenset({"running", "cancelling"})
UNKNOWN_STATE = "unknown"


@dataclass
class _Candidate:
    job_id: str
    path: Path
    state: str
    timestamp: float


def _normalize_policy(keep_last: int | None, older_than_days: float | None) -> tuple[int | None, float | None]:
    if keep_last is None and older_than_days is None:
        keep_last, older_than_days = DEFAULT_KEEP_LAST, DEFAULT_OLDER_THAN_DAYS
    if keep_last is not None:
        if isinstance(keep_last, bool) or not isinstance(keep_last, int) or keep_last < 0:
            raise RelayError("invalid_args", f"keep_last must be an integer >= 0 (got {keep_last!r})")
    if older_than_days is not None:
        if isinstance(older_than_days, bool) or not isinstance(older_than_days, (int, float)):
            raise RelayError("invalid_args", f"older_than_days must be a finite number >= 0 (got {older_than_days!r})")
        if not math.isfinite(older_than_days) or older_than_days < 0:
            raise RelayError("invalid_args", f"older_than_days must be a finite number >= 0 (got {older_than_days!r})")
        older_than_days = float(older_than_days)
    return keep_last, older_than_days


def _active_slot_ids(store: JobStore) -> set[str]:
    """Snapshot every job id claimed in active.json; an unreadable file aborts the whole sweep."""
    with file_lock(store.lock_path):
        path = store.active_path
        if not path.exists():
            return set()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RelayError("active_slots_unreadable", f"Cannot read active slot file {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise RelayError("active_slots_unreadable", f"Active slot file {path} is not a JSON object")
        return {str(job_id) for job_id in raw}


def _read_job_file(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _dir_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _job_timestamp(job: dict[str, Any], path: Path) -> float:
    for key in ("updated_at", "created_at"):
        raw = job.get(key)
        if not isinstance(raw, str):
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return _dir_mtime(path)


def _has_live_worktree(job: dict[str, Any]) -> bool:
    worktree = job.get("worktree_path")
    if not isinstance(worktree, str) or not worktree:
        return False
    try:
        return Path(worktree).expanduser().exists()
    except OSError:
        return True


def _scan(
    store: JobStore,
    active_ids: set[str],
    now: float,
    include_active_states: bool,
) -> tuple[list[_Candidate], list[dict[str, Any]], int]:
    candidates: list[_Candidate] = []
    protected: list[dict[str, Any]] = []
    total_scanned = 0
    if not store.jobs_dir.is_dir():
        return candidates, protected, total_scanned
    for entry in sorted(store.jobs_dir.iterdir(), key=lambda p: p.name):
        total_scanned += 1
        job_id = entry.name
        try:
            is_link = entry.is_symlink()
            is_dir = entry.is_dir()
        except OSError:
            protected.append({"job_id": job_id, "reason": "stat_failed"})
            continue
        if is_link:
            protected.append({"job_id": job_id, "reason": "symlink"})
            continue
        if not is_dir:
            continue
        if job_id in active_ids:
            protected.append({"job_id": job_id, "reason": "active_slot"})
            continue
        job = _read_job_file(entry / "job.json")
        if job is None:
            mtime = _dir_mtime(entry)
            if now - mtime < RECENT_UNREADABLE_SECONDS:
                protected.append({"job_id": job_id, "reason": "recent_unreadable"})
                continue
            candidates.append(_Candidate(job_id, entry, UNKNOWN_STATE, mtime))
            continue
        if _has_live_worktree(job):
            protected.append({"job_id": job_id, "reason": "live_worktree"})
            continue
        raw_state = job.get("state")
        state = raw_state if isinstance(raw_state, str) and raw_state else UNKNOWN_STATE
        if not include_active_states and state in RUNNING_STATES:
            protected.append({"job_id": job_id, "reason": "running_state"})
            continue
        candidates.append(_Candidate(job_id, entry, state, _job_timestamp(job, entry)))
    candidates.sort(key=lambda c: (c.timestamp, c.job_id), reverse=True)
    return candidates, protected, total_scanned


def _select_prune_ids(
    candidates: list[_Candidate],
    *,
    keep_last: int | None,
    older_than_days: float | None,
    now: float,
) -> set[str]:
    doomed: set[str] = set()
    if keep_last is not None:
        doomed.update(c.job_id for c in candidates[keep_last:])
    if older_than_days is not None:
        max_age = older_than_days * SECONDS_PER_DAY
        doomed.update(c.job_id for c in candidates if (now - c.timestamp) > max_age)
    return doomed


def _dir_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                info = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            total += info.st_size
    return total


def _force_writable(func: Callable[[str], Any], path: str, exc: Any) -> None:
    error = exc[1] if isinstance(exc, tuple) else exc
    if not isinstance(error, PermissionError):
        raise error
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _remove_tree(path: Path) -> None:
    # Python 3.12 renamed rmtree's failure hook from onerror to onexc; both clear read-only bits.
    hook: dict[str, Any] = {"onexc" if sys.version_info >= (3, 12) else "onerror": _force_writable}
    shutil.rmtree(path, **hook)


def prune_jobs(
    store: JobStore,
    *,
    keep_last: int | None = None,
    older_than_days: float | None = None,
    dry_run: bool = False,
    include_active_states: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Delete job directories that are provably idle and outside the retention policy.

    `keep_last` and `older_than_days` are independent filters; passing both prunes the union,
    passing neither applies the defaults (keep 20 newest AND at most 7 days old).
    """
    keep_last, older_than_days = _normalize_policy(keep_last, older_than_days)
    moment = time.time() if now is None else float(now)
    active_ids = _active_slot_ids(store)
    candidates, protected, total_scanned = _scan(store, active_ids, moment, include_active_states)
    doomed = _select_prune_ids(candidates, keep_last=keep_last, older_than_days=older_than_days, now=moment)

    pruned: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    reclaimed_bytes = 0
    kept_count = 0
    for candidate in candidates:
        if candidate.job_id not in doomed:
            kept_count += 1
            continue
        size = _dir_bytes(candidate.path)
        age_days = round(max(0.0, moment - candidate.timestamp) / SECONDS_PER_DAY, 3)
        if not dry_run:
            try:
                _remove_tree(candidate.path)
            except OSError as exc:
                errors.append({"job_id": candidate.job_id, "error": str(exc)})
                continue
        reclaimed_bytes += size
        pruned.append(
            {"job_id": candidate.job_id, "state": candidate.state, "bytes": size, "age_days": age_days}
        )

    return {
        "state_dir": str(store.root),
        "dry_run": bool(dry_run),
        "keep_last": keep_last,
        "older_than_days": older_than_days,
        "total_scanned": total_scanned,
        "pruned_count": len(pruned),
        "kept_count": kept_count,
        "protected_count": len(protected),
        "reclaimed_bytes": reclaimed_bytes,
        "pruned": pruned,
        "protected": protected,
        "errors": errors,
    }
