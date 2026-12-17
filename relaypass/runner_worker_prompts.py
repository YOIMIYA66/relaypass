"""Worker job contracts and prompt inputs for the first turn and subsequent replies."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .core import build_worker_prompt, utc_now
from .policy import WorkspaceSnapshot
from .runner_common import _nonfile_baseline


def _round_prompt(job: dict[str, Any], round_index: int, reply: str | None) -> str:
    """Keep the same edit policy and verification instructions on every worker turn."""
    worker = job["role"] == "worker"
    return build_worker_prompt(
        job["brief"] if reply is None else reply,
        allow_globs=job["allow_globs"] if worker else [],
        deny_globs=list(job.get("deny_globs") or []),
        forbid_commit=job["forbid_commit"],
        audit_logs=list(job.get("audit_logs") or []),
        round_index=round_index,
        is_reply=reply is not None,
        verify_cmds=(job.get("verify_cmds") or []) if worker else [],
    )


def _new_job(
    jid: str,
    *,
    exec_cwd: Path,
    source_cwd: Path,
    worktree_info: dict[str, str] | None,
    backup_dir: Path,
    before: WorkspaceSnapshot,
    role: str,
    adapter: Any,
    resolved_model: str,
    resolved_effort: str | None,
    brief: str,
    binary: str | None,
    allow_list: list[str],
    deny_list: list[str],
    audit_list: list[str],
    verify_list: list[str],
    forbid_commit: bool,
    allow_opaque: bool,
    allow_non_git: bool,
    enforce_verify: bool,
    review: bool | None,
    max_output_tokens: int | None,
    max_model_request_retries: int | None,
    reviewer_backend: str | None,
    reviewer_model: str | None,
    reviewer_effort: str | None,
    max_fix_rounds: int | None,
    max_files_changed: int | None,
    max_diff_lines: int | None,
    block_secrets: bool,
) -> dict[str, Any]:
    return {
        "job_id": jid,
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "state": "running",
        "cwd": str(exec_cwd),
        "source_cwd": str(source_cwd) if worktree_info else None,
        "worktree_path": worktree_info["worktree_path"] if worktree_info else None,
        "use_worktree": bool(worktree_info),
        "patch_path": None,
        "backup_dir": str(backup_dir) if not worktree_info and before.files else None,
        "role": role,
        "backend": adapter.name,
        "model": resolved_model,
        "effort": resolved_effort,
        "binary": binary,
        "allow_globs": allow_list,
        "deny_globs": deny_list,
        "audit_logs": audit_list,
        "verify_cmds": verify_list,
        "forbid_commit": bool(forbid_commit),
        "allow_opaque": bool(allow_opaque),
        "allow_non_git": bool(allow_non_git),
        "enforce_verify": bool(enforce_verify),
        "review": True if review is None else bool(review),
        "max_output_tokens": max_output_tokens,
        "max_model_request_retries": max_model_request_retries,
        "reviewer_backend": reviewer_backend,
        "reviewer_model": reviewer_model,
        "reviewer_effort": reviewer_effort,
        "max_fix_rounds": max_fix_rounds,
        "max_files_changed": max_files_changed,
        "max_diff_lines": max_diff_lines,
        "block_secrets": bool(block_secrets),
        "brief": brief.strip(),
        "native_session_id": None,
        "initial_snapshot": before.to_dict(),
        "gate_baseline": _nonfile_baseline(before),
        "touched_files": [],
        "rounds": [],
        "credits_summary": {},
        "last_verify": None,
        "last_review": None,
        "last_error": None,
        "last_error_phase": None,
    }
