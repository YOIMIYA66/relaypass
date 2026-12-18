"""Public orchestration API and compatibility seams for runner implementations."""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import runner_admin as _runner_admin
from . import runner_common as _runner_common
from . import runner_cycle as _runner_cycle
from . import runner_worker as _runner_worker
from .adapters import get_adapter, list_backends
from .core import (
    DEFAULT_TIMEOUT_SECONDS,
    RelayError as RelayError,
    RoundResult as RoundResult,
    build_reviewer_prompt as build_reviewer_prompt,
    build_worker_prompt as build_worker_prompt,
    parse_turn_response as parse_turn_response,
    utc_now,
)
from .policy import (
    WorkspaceSnapshot as WorkspaceSnapshot,
    backup_pre_dirty_files as backup_pre_dirty_files,
    capture_snapshot as capture_snapshot,
    committed_files_between as committed_files_between,
    compute_delta as compute_delta,
    create_worktree as create_worktree,
    evaluate_gate as evaluate_gate,
    export_worktree_patch as export_worktree_patch,
    filter_peer_delta as filter_peer_delta,
    find_nonfile_drift as find_nonfile_drift,
    format_verify_failure as format_verify_failure,
    git_diff_excerpt as git_diff_excerpt,
    remove_worktree as remove_worktree,
    revert_touched_files as revert_touched_files,
    run_verify_commands as run_verify_commands,
)
from .runner_common import (
    TERMINAL_STATES,
    PhaseEventCallback,
    _compact_payload as _compact_payload,
    _finalize_cancel_if_requested as _common_finalize_cancel,
    _finish_cancellation as _finish_cancellation,
    _mark_error as _mark_error,
    _nonfile_baseline as _nonfile_baseline,
    _progress as _progress,
    _recompute_credits as _recompute_credits,
    _record_partial_edits as _record_partial_edits,
    _reject_cancelling as _reject_cancelling,
    _reject_ungated_worker_error as _reject_ungated_worker_error,
    _reload_under_slot as _reload_under_slot,
    _run_adapter_round as _run_adapter_round,
    _save_round_artifacts as _save_round_artifacts,
    _save_round_job as _save_round_job,
    _set_cycle_state as _set_cycle_state,
    _state_from_worker_round as _state_from_worker_round,
    _sync_worktree_patch as _sync_worktree_patch,
)
from .store import JobStore

_review_job_impl = _runner_cycle.review_job

__all__ = [
    "TERMINAL_STATES",
    "accept_job",
    "cancel_job",
    "list_jobs_summary",
    "probe_backends",
    "reply_job",
    "revert_job",
    "review_job",
    "run_cycle",
    "show_status",
    "start_job",
]


def _forward(module: Any, names: tuple[str, ...]) -> None:
    # Public entry points re-bind on every call so monkeypatches on runner stay scoped to each invocation.
    for name in names:
        setattr(module, name, globals()[name])


def _bind_common() -> None:
    _forward(
        _runner_common,
        ("capture_snapshot", "remove_worktree", "_compact_payload", "_save_round_job", "_sync_worktree_patch"),
    )


def _bind_worker() -> None:
    _bind_common()
    _forward(
        _runner_worker,
        (
            "get_adapter",
            "capture_snapshot",
            "create_worktree",
            "remove_worktree",
            "_compact_payload",
            "_save_round_job",
            "_sync_worktree_patch",
        ),
    )


def _bind_cycle() -> None:
    _bind_common()
    _forward(
        _runner_cycle,
        (
            "get_adapter",
            "capture_snapshot",
            "run_verify_commands",
            "_compact_payload",
            "_save_round_job",
            "_sync_worktree_patch",
        ),
    )


def _bind_admin() -> None:
    _bind_common()
    _forward(_runner_admin, ("remove_worktree", "_compact_payload"))


def probe_backends(names: list[str] | None = None, *, binaries: dict[str, str] | None = None) -> dict[str, Any]:
    """Probe installed official CLI backends and report availability, versions, and models."""
    targets, bins = names or list_backends(include_fake=False), binaries or {}
    adapters = [(name, get_adapter(name)) for name in targets]
    if len(adapters) > 1:
        with ThreadPoolExecutor(max_workers=min(len(adapters), 16)) as pool:
            futures = [pool.submit(adapter.probe, binary=bins.get(name)) for name, adapter in adapters]
            return {"probed_at": utc_now(), "backends": dict(zip(targets, (f.result() for f in futures)))}
    return {"probed_at": utc_now(), "backends": {name: adapter.probe(binary=bins.get(name)) for name, adapter in adapters}}


def start_job(
    store: JobStore,
    *,
    cwd: Path,
    brief: str,
    backend: str | None = None,
    role: str = "worker",
    model: str | None = None,
    effort: str | None = None,
    job_id: str | None = None,
    allow_globs: list[str] | None = None,
    deny_globs: list[str] | None = None,
    audit_logs: list[str] | None = None,
    verify_cmds: list[str] | None = None,
    forbid_commit: bool = True,
    allow_opaque: bool = False,
    allow_non_git: bool = False,
    enforce_verify: bool = False,
    review: bool | None = None,
    use_worktree: bool = False,
    worktree_mode: str | None = None,
    protect_default_branch: bool = False,
    quiet: bool = False,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    binary: str | None = None,
    max_output_tokens: int | None = None,
    max_model_request_retries: int | None = None,
    reviewer_backend: str | None = None,
    reviewer_model: str | None = None,
    reviewer_effort: str | None = None,
    max_fix_rounds: int | None = None,
    max_files_changed: int | None = None,
    max_diff_lines: int | None = None,
    block_secrets: bool = False,
    on_event: PhaseEventCallback | None = None,
) -> dict[str, Any]:
    _bind_worker()
    return _runner_worker.start_job(
        store,
        cwd=cwd,
        brief=brief,
        backend=backend,
        role=role,
        model=model,
        effort=effort,
        job_id=job_id,
        allow_globs=allow_globs,
        deny_globs=deny_globs,
        audit_logs=audit_logs,
        verify_cmds=verify_cmds,
        forbid_commit=forbid_commit,
        allow_opaque=allow_opaque,
        allow_non_git=allow_non_git,
        enforce_verify=enforce_verify,
        review=review,
        use_worktree=use_worktree,
        worktree_mode=worktree_mode,
        protect_default_branch=protect_default_branch,
        quiet=quiet,
        timeout=timeout,
        binary=binary,
        max_output_tokens=max_output_tokens,
        max_model_request_retries=max_model_request_retries,
        reviewer_backend=reviewer_backend,
        reviewer_model=reviewer_model,
        reviewer_effort=reviewer_effort,
        max_fix_rounds=max_fix_rounds,
        max_files_changed=max_files_changed,
        max_diff_lines=max_diff_lines,
        block_secrets=block_secrets,
        on_event=on_event,
    )


def reply_job(
    store: JobStore,
    *,
    job_id: str,
    message: str,
    quiet: bool = False,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    binary: str | None = None,
    on_event: PhaseEventCallback | None = None,
) -> dict[str, Any]:
    _bind_worker()
    return _runner_worker.reply_job(
        store, job_id=job_id, message=message, quiet=quiet, timeout=timeout, binary=binary, on_event=on_event
    )


def review_job(
    store: JobStore,
    *,
    job_id: str,
    reviewer_backend: str | None = None,
    reviewer_model: str | None = None,
    reviewer_effort: str | None = None,
    verify_cmds: list[str] | None = None,
    allow_opaque: bool = False,
    quiet: bool = False,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    binary: str | None = None,
    resume_reviewer: bool | None = None,
    fix_diff_excerpt: str | None = None,
    on_event: PhaseEventCallback | None = None,
) -> dict[str, Any]:
    _bind_cycle()
    return _review_job_impl(
        store,
        job_id=job_id,
        reviewer_backend=reviewer_backend,
        reviewer_model=reviewer_model,
        reviewer_effort=reviewer_effort,
        verify_cmds=verify_cmds,
        allow_opaque=allow_opaque,
        quiet=quiet,
        timeout=timeout,
        binary=binary,
        resume_reviewer=resume_reviewer,
        fix_diff_excerpt=fix_diff_excerpt,
        on_event=on_event,
    )


def run_cycle(
    store: JobStore,
    *,
    cwd: Path | None = None,
    brief: str | None = None,
    resume_job_id: str | None = None,
    reply_message: str | None = None,
    backend: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    reviewer_backend: str | None = None,
    reviewer_model: str | None = None,
    reviewer_effort: str | None = None,
    reviewers: Sequence[dict[str, Any]] | None = None,
    job_id: str | None = None,
    allow_globs: list[str] | None = None,
    deny_globs: list[str] | None = None,
    audit_logs: list[str] | None = None,
    verify_cmds: list[str] | None = None,
    forbid_commit: bool = True,
    allow_opaque: bool = False,
    allow_non_git: bool = False,
    enforce_verify: bool | None = None,
    review: bool | None = None,
    use_worktree: bool = False,
    worktree_mode: str | None = None,
    protect_default_branch: bool = False,
    quiet: bool = False,
    max_fix_rounds: int | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    worker_binary: str | None = None,
    reviewer_binary: str | None = None,
    max_output_tokens: int | None = None,
    max_model_request_retries: int | None = None,
    max_credits: float | None = None,
    max_cost_usd: float | None = None,
    max_files_changed: int | None = None,
    max_diff_lines: int | None = None,
    block_secrets: bool = False,
    resume_reviewer: bool | None = None,
    on_event: PhaseEventCallback | None = None,
) -> dict[str, Any]:
    _bind_cycle()
    _forward(_runner_cycle, ("start_job", "reply_job", "review_job"))
    return _runner_cycle.run_cycle(
        store,
        cwd=cwd,
        brief=brief,
        resume_job_id=resume_job_id,
        reply_message=reply_message,
        backend=backend,
        model=model,
        effort=effort,
        reviewer_backend=reviewer_backend,
        reviewer_model=reviewer_model,
        reviewer_effort=reviewer_effort,
        reviewers=reviewers,
        job_id=job_id,
        allow_globs=allow_globs,
        deny_globs=deny_globs,
        audit_logs=audit_logs,
        verify_cmds=verify_cmds,
        forbid_commit=forbid_commit,
        allow_opaque=allow_opaque,
        allow_non_git=allow_non_git,
        enforce_verify=enforce_verify,
        review=review,
        use_worktree=use_worktree,
        worktree_mode=worktree_mode,
        protect_default_branch=protect_default_branch,
        quiet=quiet,
        max_fix_rounds=max_fix_rounds,
        timeout=timeout,
        worker_binary=worker_binary,
        reviewer_binary=reviewer_binary,
        max_output_tokens=max_output_tokens,
        max_model_request_retries=max_model_request_retries,
        max_credits=max_credits,
        max_cost_usd=max_cost_usd,
        max_files_changed=max_files_changed,
        max_diff_lines=max_diff_lines,
        block_secrets=block_secrets,
        resume_reviewer=resume_reviewer,
        on_event=on_event,
    )


def accept_job(store: JobStore, *, job_id: str, note: str = "", keep_worktree: bool = False) -> dict[str, Any]:
    _bind_admin()
    return _runner_admin.accept_job(store, job_id=job_id, note=note, keep_worktree=keep_worktree)


def cancel_job(store: JobStore, *, job_id: str, reason: str = "", keep_worktree: bool = False) -> dict[str, Any]:
    _bind_admin()
    return _runner_admin.cancel_job(store, job_id=job_id, reason=reason, keep_worktree=keep_worktree)


def revert_job(store: JobStore, *, job_id: str, reason: str = "") -> dict[str, Any]:
    _bind_admin()
    return _runner_admin.revert_job(store, job_id=job_id, reason=reason)


def show_status(store: JobStore, *, job_id: str) -> dict[str, Any]:
    _bind_admin()
    return _runner_admin.show_status(store, job_id=job_id)


def list_jobs_summary(store: JobStore, *, limit: int = 30) -> dict[str, Any]:
    _bind_admin()
    return _runner_admin.list_jobs_summary(store, limit=limit)


def _finalize_cancel_if_requested(store: JobStore, job_id: str) -> dict[str, Any] | None:
    _bind_common()
    return _common_finalize_cancel(store, job_id)
