"""Worker and readonly job execution."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any

from .adapters import get_adapter, list_backends
from .core import DEFAULT_TIMEOUT_SECONDS, RelayError, build_worker_prompt, parse_turn_response, utc_now
from .policy import (
    WorkspaceSnapshot,
    backup_pre_dirty_files,
    capture_snapshot,
    committed_files_between,
    compute_delta,
    create_worktree,
    evaluate_gate,
    filter_peer_delta,
    remove_worktree,
    resolve_worktree_decision,
)
from .policy_content import validate_content_gate_args
from .runner_common import (
    TERMINAL_STATES,
    PhaseEventCallback,
    _compact_payload,
    _emit_completed,
    _emit_gate_checked,
    _emit_worker_started,
    _finalize_cancel_if_requested,
    _mark_error,
    _nonfile_baseline,
    _progress,
    _recompute_credits,
    _record_partial_edits,
    _reject_cancelling,
    _reload_under_slot,
    _run_adapter_round,
    _save_round_artifacts,
    _save_round_job,
    _state_from_worker_round,
    _sync_worktree_patch,
    attach_events_log,
)
from .store import JobStore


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


def _start_gate(
    exec_cwd: Path,
    job: dict[str, Any],
    before: WorkspaceSnapshot,
    after: WorkspaceSnapshot,
    peer_globs: list[str],
) -> Any:
    role = job["role"]
    allow_list = job["allow_globs"]
    deny_list = job["deny_globs"]
    touched = filter_peer_delta(
        compute_delta(before, after),
        role=role,
        allow_globs=allow_list,
        deny_globs=deny_list,
        ignore_peer_globs=peer_globs,
    )
    if not job["forbid_commit"] and before.head and after.head and before.head != after.head:
        committed = committed_files_between(exec_cwd, before.head, after.head)
        touched = sorted(
            set(touched)
            | set(
                filter_peer_delta(
                    committed,
                    role=role,
                    allow_globs=allow_list,
                    deny_globs=deny_list,
                    ignore_peer_globs=peer_globs,
                )
            )
        )
    return evaluate_gate(
        before,
        after,
        role=role,
        allow_globs=allow_list,
        deny_globs=deny_list,
        forbid_commit=job["forbid_commit"],
        allow_non_git=job["allow_non_git"],
        touched_override=touched,
        cwd=exec_cwd,
        max_files_changed=job.get("max_files_changed"),
        max_diff_lines=job.get("max_diff_lines"),
        block_secrets=bool(job.get("block_secrets", False)),
    )


def _round_progress(quiet: bool, role: str, round_index: int, result: Any, parsed: Any, gate: Any) -> None:
    credits = f", {result.credits:.3f} credits" if isinstance(result.credits, (int, float)) else ""
    _progress(
        quiet,
        f"{role} round {round_index} done ({result.duration_ms / 1000:.1f}s{credits}) -> "
        f"status={parsed.status}, gate={'PASS' if gate.passed else 'FAIL'} ({len(gate.touched_files)} files)",
    )


def _run_start_round(
    store: JobStore,
    job: dict[str, Any],
    adapter: Any,
    before: WorkspaceSnapshot,
    peer_before: list[str],
    quiet: bool,
    timeout: int,
    on_event: PhaseEventCallback | None,
) -> dict[str, Any]:
    jid = job["job_id"]
    role = job["role"]
    exec_cwd = Path(job["cwd"])
    audit_list = job["audit_logs"]
    round_index = 1
    rdir = store.round_dir(jid, round_index)
    prompt = build_worker_prompt(
        job["brief"],
        allow_globs=job["allow_globs"] if role == "worker" else [],
        deny_globs=job["deny_globs"],
        forbid_commit=job["forbid_commit"],
        audit_logs=audit_list,
        round_index=round_index,
        is_reply=False,
        verify_cmds=(job.get("verify_cmds") or []) if role == "worker" else [],
    )
    _progress(quiet, f"{role} round 1 ({adapter.name}/{job['model']}) starting job={jid}...")
    try:
        _emit_worker_started(on_event, job, adapter, round_index, False)
        result = _run_adapter_round(
            store,
            jid,
            adapter,
            prompt=prompt,
            cwd=exec_cwd,
            role=role,
            model=job["model"],
            effort=job["effort"],
            resume_session_id=None,
            round_dir=rdir,
            timeout=timeout,
            binary=job["binary"],
            max_output_tokens=job["max_output_tokens"],
            max_model_request_retries=job["max_model_request_retries"],
        )
        after = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=job["deny_globs"])
        peer_after = store.peer_worker_allow_globs(jid, cwd=exec_cwd)
        gate = _start_gate(exec_cwd, job, before, after, sorted(set(peer_before) | set(peer_after)))
        _emit_gate_checked(on_event, jid, round_index, role, gate)
        parsed = parse_turn_response(result.response_text, role=role)
        rec = _save_round_artifacts(
            rdir,
            prompt=prompt,
            result=result,
            parsed=parsed.to_dict(),
            gate=gate.to_dict(),
            kind=role,
            round_index=round_index,
        )
        job["native_session_id"] = result.native_session_id
        job["touched_files"] = list(gate.touched_files)
        _sync_worktree_patch(store, job, exec_cwd)
        job["rounds"].append(rec)
        job["credits_summary"] = _recompute_credits(job["rounds"])
        job["state"] = _state_from_worker_round(role, gate.passed, parsed.status)
        job["last_error"] = None
        job["last_error_phase"] = None
        _save_round_job(store, job)
    except BaseException as exc:
        finalized = _finalize_cancel_if_requested(store, jid)
        if finalized is not None:
            return finalized
        _record_partial_edits(store, job, exec_cwd=exec_cwd, before=before, audit_list=audit_list)
        _mark_error(store, job, exc, phase=role)
        raise
    _round_progress(quiet, role, round_index, result, parsed, gate)
    payload = _finalize_cancel_if_requested(store, jid) or _compact_payload(job)
    _emit_completed(on_event, jid, "start", payload)
    return payload


def _prepare_worktree(
    store: JobStore,
    jid: str,
    source_cwd: Path,
    *,
    use_worktree: bool,
    worktree_mode: str | None,
    protect_default_branch: bool,
    role: str,
    quiet: bool,
) -> tuple[dict[str, str] | None, Path, bool]:
    has_peer_writer = bool(store.peer_worker_allow_globs(jid, cwd=source_cwd))
    effective, reason = resolve_worktree_decision(
        source_cwd,
        use_worktree=use_worktree,
        worktree_mode=worktree_mode,
        protect_default_branch=protect_default_branch,
        has_peer_writer=has_peer_writer,
        role=role,
    )
    if not effective:
        return None, source_cwd, False
    info = create_worktree(source_cwd, store.root / "worktrees" / jid)
    exec_cwd = Path(info["worktree_path"])
    _progress(quiet, f"created isolated worktree at {exec_cwd} ({reason})")
    return info, exec_cwd, True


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
    use_worktree: bool = False, worktree_mode: str | None = None, protect_default_branch: bool = False,
    quiet: bool = False,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    binary: str | None = None,
    max_output_tokens: int | None = None,
    max_model_request_retries: int | None = None,
    reviewer_backend: str | None = None,
    reviewer_model: str | None = None,
    reviewer_effort: str | None = None,
    max_fix_rounds: int | None = None,
    max_files_changed: int | None = None, max_diff_lines: int | None = None, block_secrets: bool = False,
    on_event: PhaseEventCallback | None = None,
) -> dict[str, Any]:
    validate_content_gate_args(max_files_changed=max_files_changed, max_diff_lines=max_diff_lines, block_secrets=block_secrets)
    if not backend:
        raise RelayError(
            "backend_required",
            f"Specify --backend ({'|'.join(list_backends())}) or configure `backend` in "
            ".relaypass.toml / ~/.config/relaypass/config.toml",
        )
    if role not in ("worker", "readonly"):
        raise RelayError("invalid_role", f"start_job supports role 'worker' or 'readonly', got {role!r}")
    source_cwd = cwd.resolve()
    if not source_cwd.is_dir():
        raise RelayError("invalid_cwd", f"Working directory does not exist: {source_cwd}")
    if not (brief or "").strip():
        raise RelayError("empty_brief", "Task brief cannot be empty")
    adapter = get_adapter(backend)
    resolved_model, resolved_effort = adapter.resolve_model(
        model, effort, role=role, allow_opaque=allow_opaque, binary=binary
    )
    allow_list = list(allow_globs or [])
    deny_list = list(deny_globs or [])
    audit_list = list(audit_logs or [])
    verify_list = list(verify_cmds or [])
    jid = store.validate_job_id(job_id) if job_id else store.make_job_id(f"{backend}-{role}")
    if store.job_file(jid).exists():
        raise RelayError("job_exists", f"Job {jid!r} already exists in {store.jobs_dir}")
    with contextlib.suppress(OSError):
        store.cancel_marker_path(jid).unlink(missing_ok=True)
    worktree_info, exec_cwd, effective_use_worktree = _prepare_worktree(
        store, jid, source_cwd, use_worktree=use_worktree, worktree_mode=worktree_mode,
        protect_default_branch=protect_default_branch, role=role, quiet=quiet,
    )
    try:
        store.acquire_slot(jid, cwd=exec_cwd, role=role, allow_globs=allow_list)
    except Exception:
        if worktree_info:
            remove_worktree(source_cwd, Path(worktree_info["worktree_path"]))
        raise
    job_created = False
    try:
        peer_before = store.peer_worker_allow_globs(jid, cwd=exec_cwd)
        before = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
        backup_dir = store.job_dir(jid) / "pre_dirty_backups"
        if not effective_use_worktree and before.files:
            backup_pre_dirty_files(exec_cwd, before, backup_dir)
        job = _new_job(
            jid,
            exec_cwd=exec_cwd,
            source_cwd=source_cwd,
            worktree_info=worktree_info,
            backup_dir=backup_dir,
            before=before,
            role=role,
            adapter=adapter,
            resolved_model=resolved_model,
            resolved_effort=resolved_effort,
            brief=brief,
            binary=binary,
            allow_list=allow_list,
            deny_list=deny_list,
            audit_list=audit_list,
            verify_list=verify_list,
            forbid_commit=forbid_commit,
            allow_opaque=allow_opaque,
            allow_non_git=allow_non_git,
            enforce_verify=enforce_verify,
            review=review,
            max_output_tokens=max_output_tokens,
            max_model_request_retries=max_model_request_retries,
            reviewer_backend=reviewer_backend,
            reviewer_model=reviewer_model,
            reviewer_effort=reviewer_effort,
            max_fix_rounds=max_fix_rounds,
            max_files_changed=max_files_changed, max_diff_lines=max_diff_lines, block_secrets=block_secrets,
        )
        store.create_job(job)
        job_created = True
        tracked_on_event = attach_events_log(store.job_dir(jid) / "events.jsonl", on_event)
        return _run_start_round(store, job, adapter, before, peer_before, quiet, timeout, tracked_on_event)
    except BaseException:
        if worktree_info and not job_created:
            with contextlib.suppress(Exception):
                remove_worktree(source_cwd, Path(worktree_info["worktree_path"]))
        raise
    finally:
        store.release_slot(jid, pid=os.getpid())
        _finalize_cancel_if_requested(store, jid)


def _reply_gate(
    exec_cwd: Path,
    job: dict[str, Any],
    before: WorkspaceSnapshot,
    after: WorkspaceSnapshot,
    nonfile_snap: WorkspaceSnapshot,
    peer_globs: list[str],
) -> tuple[Any, list[str]]:
    role = job["role"]
    allow_list = job["allow_globs"]
    deny_list = job["deny_globs"]
    round_delta = filter_peer_delta(
        compute_delta(before, after),
        role=role,
        allow_globs=allow_list,
        deny_globs=deny_list,
        ignore_peer_globs=peer_globs,
    )
    raw_init = job.get("initial_snapshot")
    init_snap = WorkspaceSnapshot.from_dict(raw_init) if isinstance(raw_init, dict) and raw_init else before
    committed: set[str] = set()
    if not job["forbid_commit"] and init_snap.head and after.head and init_snap.head != after.head:
        committed = set(
            filter_peer_delta(
                committed_files_between(exec_cwd, init_snap.head, after.head),
                role=role,
                allow_globs=allow_list,
                deny_globs=deny_list,
                ignore_peer_globs=peer_globs,
            )
        )
    candidates = set(job.get("touched_files") or []) | set(round_delta) | committed
    cumulative = sorted(f for f in candidates if f in committed or init_snap.files.get(f) != after.files.get(f))
    gate = evaluate_gate(
        nonfile_snap,
        after,
        role=role,
        allow_globs=allow_list,
        deny_globs=deny_list,
        forbid_commit=job["forbid_commit"],
        allow_non_git=job["allow_non_git"],
        touched_override=cumulative,
        cwd=exec_cwd,
        content_base_head=init_snap.head,
        max_files_changed=job.get("max_files_changed"),
        max_diff_lines=job.get("max_diff_lines"),
        block_secrets=bool(job.get("block_secrets", False)),
    )
    return gate, cumulative


def _run_reply_round(
    store: JobStore,
    job: dict[str, Any],
    adapter: Any,
    message: str,
    quiet: bool,
    timeout: int,
    binary: str | None,
    on_event: PhaseEventCallback | None,
) -> dict[str, Any]:
    job_id = job["job_id"]
    resolved_cwd = Path(job["cwd"]).resolve()
    role = job["role"]
    sid = job["native_session_id"]
    audit_list = list(job.get("audit_logs") or [])
    deny_list = list(job.get("deny_globs") or [])
    peer_before = store.peer_worker_allow_globs(job_id, cwd=resolved_cwd)
    before = capture_snapshot(resolved_cwd, audit_logs=audit_list, deny_globs=deny_list)
    prev_state = job["state"]
    if prev_state not in ("gate_failed", "error"):
        job["gate_baseline"] = _nonfile_baseline(before)
    elif not job.get("gate_baseline"):
        job["gate_baseline"] = job.get("initial_snapshot") or _nonfile_baseline(before)
    nonfile_snap = WorkspaceSnapshot.from_dict(job["gate_baseline"])
    job["state"] = "running"
    _save_round_job(store, job)
    round_index = len(job.get("rounds") or []) + 1
    rdir = store.round_dir(job_id, round_index)
    prompt = build_worker_prompt(
        message,
        allow_globs=job["allow_globs"] if role == "worker" else [],
        deny_globs=deny_list,
        forbid_commit=job["forbid_commit"],
        audit_logs=audit_list,
        round_index=round_index,
        is_reply=True,
        verify_cmds=(job.get("verify_cmds") or []) if role == "worker" else [],
    )
    _progress(quiet, f"{role} round {round_index} ({adapter.name}/{job['model']}) resuming session={sid[:8]}...")
    try:
        _emit_worker_started(on_event, job, adapter, round_index, True)
        result = _run_adapter_round(
            store,
            job_id,
            adapter,
            prompt=prompt,
            cwd=resolved_cwd,
            role=role,
            model=job["model"],
            effort=job.get("effort"),
            resume_session_id=sid,
            round_dir=rdir,
            timeout=timeout,
            binary=binary or job.get("binary"),
            max_output_tokens=job.get("max_output_tokens"),
            max_model_request_retries=job.get("max_model_request_retries"),
        )
        after = capture_snapshot(resolved_cwd, audit_logs=audit_list, deny_globs=deny_list)
        peer_after = store.peer_worker_allow_globs(job_id, cwd=resolved_cwd)
        peer_globs = sorted(set(peer_before) | set(peer_after))
        gate, cumulative = _reply_gate(resolved_cwd, job, before, after, nonfile_snap, peer_globs)
        _emit_gate_checked(on_event, job_id, round_index, role, gate)
        parsed = parse_turn_response(result.response_text, role=role)
        rec = _save_round_artifacts(
            rdir,
            prompt=prompt,
            result=result,
            parsed=parsed.to_dict(),
            gate=gate.to_dict(),
            kind=role,
            round_index=round_index,
        )
        job["native_session_id"] = result.native_session_id or sid
        job["touched_files"] = cumulative
        _sync_worktree_patch(store, job, resolved_cwd)
        job["rounds"].append(rec)
        job["credits_summary"] = _recompute_credits(job["rounds"])
        job["state"] = _state_from_worker_round(role, gate.passed, parsed.status)
        job["last_error"] = None
        job["last_error_phase"] = None
        _save_round_job(store, job)
    except BaseException as exc:
        finalized = _finalize_cancel_if_requested(store, job_id)
        if finalized is not None:
            return finalized
        _record_partial_edits(store, job, exec_cwd=resolved_cwd, before=before, audit_list=audit_list)
        _mark_error(store, job, exc, phase=role)
        raise
    _round_progress(quiet, role, round_index, result, parsed, gate)
    payload = _finalize_cancel_if_requested(store, job_id) or _compact_payload(job)
    _emit_completed(on_event, job_id, "reply", payload)
    return payload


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
    if not (message or "").strip():
        raise RelayError("empty_message", "Reply message cannot be empty")
    job = store.load_job(job_id)
    _reject_cancelling(job)
    if job["state"] in TERMINAL_STATES:
        raise RelayError("job_terminal", f"Job {job_id!r} is already {job['state']!r} and cannot be resumed")
    if not job.get("native_session_id"):
        raise RelayError("session_unresumable", f"Job {job_id!r} has no recorded native_session_id; cannot resume")
    resolved_cwd = Path(job["cwd"]).resolve()
    get_adapter(job["backend"])
    store.acquire_slot(
        job_id, cwd=resolved_cwd, role=job["role"], allow_globs=list(job.get("allow_globs") or [])
    )
    try:
        job = _reload_under_slot(store, job_id)
        if not job.get("native_session_id"):
            raise RelayError("session_unresumable", f"Job {job_id!r} has no recorded native_session_id; cannot resume")
        adapter = get_adapter(job["backend"])
        tracked_on_event = attach_events_log(store.job_dir(job_id) / "events.jsonl", on_event)
        return _run_reply_round(store, job, adapter, message, quiet, timeout, binary, tracked_on_event)
    finally:
        store.release_slot(job_id, pid=os.getpid())
        _finalize_cancel_if_requested(store, job_id)
