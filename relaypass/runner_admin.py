"""Administrative job transitions and read-only summaries."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from .core import utc_now
from .hub_store import assert_job_mechanically_applicable
from .policy import find_nonfile_drift, remove_worktree, revert_touched_files
from .process import file_lock
from .runner_common import _compact_payload, _reject_cancelling, _reload_under_slot
from .store import JobStore


def accept_job(store: JobStore, *, job_id: str, note: str = "", keep_worktree: bool = False) -> dict[str, Any]:
    with store.hold_job(job_id, op="accept"):
        job = store.load_job(job_id)
        _reject_cancelling(job)
        assert_job_mechanically_applicable(job)
        wt_removed = False
        if job.get("use_worktree") and job.get("source_cwd") and job.get("worktree_path") and not keep_worktree:
            wt_removed = remove_worktree(Path(job["source_cwd"]), Path(job["worktree_path"]))
        job["state"] = "accepted"
        job["acceptance"] = {"accepted_at": utc_now(), "note": note.strip(), "worktree_removed": wt_removed}
        store.save_job(job)
    return _compact_payload(job, extra={"acceptance": job["acceptance"]})


def cancel_job(store: JobStore, *, job_id: str, reason: str = "", keep_worktree: bool = False) -> dict[str, Any]:
    marker = store.cancel_marker_path(job_id)
    with file_lock(store.lock_path):
        slot = store._read_active_unlocked().get(job_id)
        if slot is not None and slot.get("role") != "admin":
            job = store.load_job(job_id)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(reason.strip() + "\n", encoding="utf-8", newline="\n")
            job["state"] = "cancelling"
            job["cancellation"] = {
                "status": "cancelling",
                "requested_at": utc_now(),
                "reason": reason.strip(),
                "worktree_removed": False,
                "keep_worktree": keep_worktree,
            }
            store.save_job(job)
            return _compact_payload(job, extra={"cancellation": job["cancellation"]})
    with store.hold_job(job_id, op="cancel"):
        with contextlib.suppress(OSError):
            marker.unlink(missing_ok=True)
        job = store.load_job(job_id)
        wt_removed = False
        if job.get("use_worktree") and job.get("source_cwd") and job.get("worktree_path") and not keep_worktree:
            wt_removed = remove_worktree(Path(job["source_cwd"]), Path(job["worktree_path"]))
        job["state"] = "cancelled"
        job["cancellation"] = {"cancelled_at": utc_now(), "reason": reason.strip(), "worktree_removed": wt_removed}
        store.save_job(job)
    return _compact_payload(job, extra={"cancellation": job["cancellation"]})


def revert_job(store: JobStore, *, job_id: str, reason: str = "") -> dict[str, Any]:
    with store.hold_job(job_id, op="revert"):
        job = _reload_under_slot(store, job_id)
        prev_state = job["state"]
        if job.get("use_worktree") and job.get("source_cwd") and job.get("worktree_path"):
            wt_removed = remove_worktree(Path(job["source_cwd"]), Path(job["worktree_path"]))
            revert_info: dict[str, Any] = {
                "reverted_at": utc_now(),
                "reason": reason.strip(),
                "worktree_removed": wt_removed,
                "restored": [],
                "deleted": [],
                "skipped": [],
            }
            if prev_state in ("gate_failed", "revert_incomplete", "error"):
                baseline = job.get("gate_baseline") or job.get("initial_snapshot") or {}
                revert_info["skipped"].extend(
                    find_nonfile_drift(Path(job["source_cwd"]), baseline, shared_only=True)
                )
        else:
            backup_dir = Path(job["backup_dir"]) if job.get("backup_dir") else None
            outcome = revert_touched_files(
                Path(job["cwd"]),
                list(job.get("touched_files") or []),
                job.get("initial_snapshot") or {},
                backup_dir,
            )
            if prev_state in ("gate_failed", "revert_incomplete", "error"):
                baseline = job.get("gate_baseline") or job.get("initial_snapshot") or {}
                outcome["skipped"].extend(find_nonfile_drift(Path(job["cwd"]), baseline))
            revert_info = {
                "reverted_at": utc_now(),
                "reason": reason.strip(),
                "worktree_removed": False,
                **outcome,
            }
        job["state"] = "revert_incomplete" if revert_info["skipped"] else "reverted"
        job["revert"] = revert_info
        store.save_job(job)
    return _compact_payload(job, extra={"revert": revert_info})


def show_status(store: JobStore, *, job_id: str) -> dict[str, Any]:
    job = store.load_job(job_id)
    return _compact_payload(job, extra={"rounds": job.get("rounds") or []})


def list_jobs_summary(store: JobStore, *, limit: int = 30) -> dict[str, Any]:
    active = store.active_slots()
    jobs = store.list_jobs(limit=limit)
    return {
        "state_dir": str(store.root),
        "max_concurrent": store.max_concurrent,
        "active_count": len(active),
        "active_slots": active,
        "jobs": [
            {
                "job_id": j["job_id"],
                "state": j.get("state"),
                "backend": j.get("backend"),
                "model": j.get("model"),
                "role": j.get("role"),
                "rounds_count": len(j.get("rounds") or []),
                "touched_count": len(j.get("touched_files") or []),
                "credits": (j.get("credits_summary") or {}).get("total_credits"),
                "updated_at": j.get("updated_at"),
                "cwd": j.get("cwd"),
            }
            for j in jobs
        ],
    }
