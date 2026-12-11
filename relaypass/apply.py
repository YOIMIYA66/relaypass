"""Fail-closed application of exported job patches and touched-file overlap checks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .core import RelayError, utc_now
from .policy import _git_raw, remove_worktree
from .store import JobStore


def check_patch_overlaps(store: JobStore, job_ids: list[str]) -> dict[str, Any]:
    owners: dict[str, set[str]] = {}
    for job_id in job_ids:
        job = store.load_job(job_id)
        for path in job.get("touched_files") or []:
            owners.setdefault(str(path), set()).add(job_id)
    overlaps = {path: sorted(ids) for path, ids in sorted(owners.items()) if len(ids) >= 2}
    return {"job_ids": job_ids, "has_overlaps": bool(overlaps), "overlaps": overlaps}


def _stderr(result: Any) -> str:
    return bytes(result.stderr or b"").decode("utf-8", errors="replace").strip()


def _apply_error(code: str, job_id: str, patch_path: Path, result: Any) -> RelayError:
    action = "check" if code == "patch_apply_conflict" else "apply"
    stderr = _stderr(result)
    return RelayError(
        code,
        f"git apply {action} failed for job {job_id!r}: {stderr}",
        details={"job_id": job_id, "patch_path": str(patch_path), "stderr": stderr},
    )


def apply_job_patch(
    store: JobStore,
    *,
    job_id: str,
    target_cwd: Path | None = None,
    check_only: bool = False,
    three_way: bool = True,
    accept_after: bool = False,
) -> dict[str, Any]:
    with store.hold_job(job_id, op="apply"):
        job = store.load_job(job_id)
        if job["state"] in {"cancelling", "cancelled", "reverted", "gate_failed"}:
            raise RelayError(
                "job_not_applicable",
                f"Job {job_id!r} is {job['state']!r} and its patch cannot be applied",
            )
        raw_patch = job.get("patch_path")
        patch_path = Path(raw_patch).expanduser().resolve() if raw_patch else None
        if patch_path is None or not patch_path.is_file():
            raise RelayError("patch_not_found", f"Patch for job {job_id!r} was not found: {raw_patch or '(none)'}")
        dest = (target_cwd or Path(job.get("source_cwd") or job["cwd"])).expanduser().resolve()
        inside = _git_raw(dest, "rev-parse", "--is-inside-work-tree")
        if inside.returncode != 0 or inside.stdout.strip().lower() != b"true":
            raise RelayError("target_not_git", f"Apply target is not a git work tree: {dest}")
        check_args = ("apply", "--check", *(("--3way",) if three_way else ()), str(patch_path))
        checked = _git_raw(dest, *check_args)
        if checked.returncode != 0:
            raise _apply_error("patch_apply_conflict", job_id, patch_path, checked)
        if check_only:
            return {
                "job_id": job_id,
                "state": job["state"],
                "target_cwd": str(dest),
                "patch_path": str(patch_path),
                "check_only": True,
                "applied": False,
                "clean": True,
                "three_way": three_way,
                "touched_files": list(job.get("touched_files") or []),
            }
        apply_args = ("apply", *(("--3way",) if three_way else ()), str(patch_path))
        applied = _git_raw(dest, *apply_args)
        if applied.returncode != 0:
            raise _apply_error("patch_apply_failed", job_id, patch_path, applied)
        job["applied"] = {"applied_at": utc_now(), "target_cwd": str(dest), "three_way": three_way}
        worktree_removed = False
        if accept_after:
            if job.get("use_worktree") and job.get("source_cwd") and job.get("worktree_path"):
                worktree_removed = remove_worktree(Path(job["source_cwd"]), Path(job["worktree_path"]))
            job["state"] = "accepted"
            job["acceptance"] = {
                "accepted_at": utc_now(),
                "note": "",
                "worktree_removed": worktree_removed,
            }
        store.save_job(job)
    payload = {
        "job_id": job_id,
        "state": job["state"],
        "applied": True,
        "clean": True,
        "target_cwd": str(dest),
        "patch_path": str(patch_path),
        "three_way": three_way,
        "touched_files": list(job.get("touched_files") or []),
        "worktree_removed": worktree_removed,
    }
    if accept_after:
        payload["acceptance"] = job["acceptance"]
    return payload
