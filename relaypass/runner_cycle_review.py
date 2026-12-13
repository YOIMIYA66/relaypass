"""Independent reviewer resolution, execution, and review gating."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .adapters import get_adapter
from .core import DEFAULT_TIMEOUT_SECONDS, RelayError, build_reviewer_prompt, parse_turn_response
from .policy import capture_snapshot, committed_files_between, evaluate_gate, git_diff_excerpt
from .runner_common import (
    TERMINAL_STATES,
    PhaseEventCallback,
    _compact_payload,
    _emit_completed,
    _emit_gate_checked,
    _emit_review_completed,
    _emit_review_started,
    _finalize_cancel_if_requested,
    _mark_error,
    _progress,
    _recompute_credits,
    _record_partial_edits,
    _reject_cancelling,
    _reject_ungated_worker_error,
    _reload_under_slot,
    _run_adapter_round,
    _save_round_artifacts,
    _save_round_job,
    _sync_worktree_patch,
    attach_events_log,
)
from .store import JobStore


def _latest_worker_response(job: dict[str, Any]) -> str:
    for round_record in reversed(job.get("rounds") or []):
        if round_record.get("kind") in ("worker", "readonly"):
            response_path = round_record.get("response_path")
            if response_path and Path(response_path).is_file():
                return Path(response_path).read_text(encoding="utf-8", errors="replace")
            return str((round_record.get("parsed") or {}).get("summary") or "")
    return ""


def _resolve_reviewer(
    job: dict[str, Any],
    reviewer_backend: str | None,
    reviewer_model: str | None,
    reviewer_effort: str | None,
    allow_opaque: bool,
    binary: str | None,
) -> tuple[Any, str, str | None, str | None]:
    stored_backend = job.get("reviewer_backend") or job["backend"]
    backend_name = reviewer_backend or stored_backend
    same_backend = reviewer_backend is None or backend_name == stored_backend
    model = reviewer_model if reviewer_model is not None else (job.get("reviewer_model") if same_backend else None)
    effort = reviewer_effort if reviewer_effort is not None else (job.get("reviewer_effort") if same_backend else None)
    use_binary = binary
    if use_binary is None and backend_name == job["backend"]:
        use_binary = job.get("binary")
    adapter = get_adapter(backend_name)
    resolved_model, resolved_effort = adapter.resolve_model(
        model, effort, role="reviewer", allow_opaque=allow_opaque or bool(job.get("allow_opaque")), binary=use_binary
    )
    return adapter, resolved_model, resolved_effort, use_binary


def _review_gate(
    store: JobStore,
    job: dict[str, Any],
    exec_cwd: Path,
    before: Any,
    after: Any,
    peer_globs: list[str],
) -> Any:
    gate = evaluate_gate(
        before, after, role="reviewer", forbid_commit=True,
        allow_non_git=bool(job.get("allow_non_git", False)), ignore_peer_globs=peer_globs,
    )
    if gate.touched_files:
        initial = job.get("initial_snapshot") or {}
        init_files = initial.get("files") or {}
        committed: set[str] = set()
        if not job.get("forbid_commit", True) and initial.get("head") and after.head and initial["head"] != after.head:
            committed = set(committed_files_between(exec_cwd, initial["head"], after.head))
        candidates = set(job.get("touched_files") or []) | set(gate.touched_files)
        job["touched_files"] = sorted(
            path for path in candidates if path in committed or init_files.get(path) != after.files.get(path)
        )
        _sync_worktree_patch(store, job, exec_cwd)
    return gate


def _review_state(gate_passed: bool, status: str) -> str:
    if not gate_passed:
        return "gate_failed"
    if status == "PASS":
        return "ready_for_final_review"
    if status == "NEED_INPUT":
        return "need_input"
    if status == "BLOCKED":
        return "blocked"
    return "review_failed"


def _run_review_round(
    store: JobStore,
    job: dict[str, Any],
    adapter: Any,
    resolved_model: str,
    resolved_effort: str | None,
    use_binary: str | None,
    effective_verify: list[str],
    quiet: bool,
    timeout: int,
    on_event: PhaseEventCallback | None,
) -> dict[str, Any]:
    job_id = job["job_id"]
    exec_cwd = Path(job["cwd"]).resolve()
    audit_list = list(job.get("audit_logs") or [])
    deny_list = list(job.get("deny_globs") or [])
    peer_before = store.peer_worker_allow_globs(job_id, cwd=exec_cwd)
    before = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
    touched = list(job.get("touched_files") or [])
    initial_head = (job.get("initial_snapshot") or {}).get("head")
    base_head = initial_head if not job.get("forbid_commit", True) else None
    diff_excerpt = git_diff_excerpt(exec_cwd, touched, base_head=base_head)
    round_index = len(job.get("rounds") or []) + 1
    round_dir = store.round_dir(job_id, round_index)
    prompt = build_reviewer_prompt(
        job["brief"], worker_report=_latest_worker_response(job), changed_files=touched,
        diff_excerpt=diff_excerpt, verify_cmds=effective_verify, deny_globs=deny_list, round_index=round_index,
    )
    _progress(quiet, f"reviewer round {round_index} ({adapter.name}/{resolved_model}) starting zero-context review...")
    try:
        _emit_review_started(on_event, job_id, round_index, adapter, resolved_model)
        result = _run_adapter_round(
            store, job_id, adapter, prompt=prompt, cwd=exec_cwd, role="reviewer", model=resolved_model,
            effort=resolved_effort, resume_session_id=None, round_dir=round_dir, timeout=timeout, binary=use_binary,
            max_output_tokens=job.get("max_output_tokens"),
            max_model_request_retries=job.get("max_model_request_retries"),
        )
        after = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
        peer_after = store.peer_worker_allow_globs(job_id, cwd=exec_cwd)
        gate = _review_gate(store, job, exec_cwd, before, after, sorted(set(peer_before) | set(peer_after)))
        _emit_gate_checked(on_event, job_id, round_index, "reviewer", gate)
        parsed = parse_turn_response(result.response_text, role="reviewer")
        record = _save_round_artifacts(
            round_dir, prompt=prompt, result=result, parsed=parsed.to_dict(), gate=gate.to_dict(),
            kind="review", round_index=round_index,
        )
        job["rounds"].append(record)
        job["credits_summary"] = _recompute_credits(job["rounds"])
        job["last_review"] = {
            "round_index": round_index, "backend": result.backend, "model": result.model, "effort": result.effort,
            "verdict": parsed.status, "inferred": parsed.inferred, "summary": parsed.summary,
            "question": parsed.question, "reason": parsed.reason, "gate_passed": gate.passed,
            "gate_violations": gate.violations, "report_path": record["response_path"], "credits": result.credits,
        }
        job["state"] = _review_state(gate.passed, parsed.status)
        job["last_error"] = None
        job["last_error_phase"] = None
        _save_round_job(store, job)
        _emit_review_completed(on_event, job_id, round_index, result, parsed, gate)
    except BaseException as exc:
        finalized = _finalize_cancel_if_requested(store, job_id)
        if finalized is not None:
            return finalized
        _record_partial_edits(store, job, exec_cwd=exec_cwd, before=before, audit_list=audit_list)
        _mark_error(store, job, exc, phase="reviewer", update_session=False)
        raise
    credits = f", {result.credits:.3f} credits" if isinstance(result.credits, (int, float)) else ""
    _progress(
        quiet,
        f"reviewer round {round_index} done ({result.duration_ms / 1000:.1f}s{credits}) -> "
        f"verdict={parsed.status}, gate={'PASS' if gate.passed else 'FAIL'}",
    )
    payload = _finalize_cancel_if_requested(store, job_id) or _compact_payload(job)
    _emit_completed(on_event, job_id, "review", payload)
    return payload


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
    on_event: PhaseEventCallback | None = None,
) -> dict[str, Any]:
    job = store.load_job(job_id)
    _reject_cancelling(job)
    if job["state"] in TERMINAL_STATES:
        raise RelayError("job_terminal", f"Job {job_id!r} is already {job['state']!r}")
    if job["state"] == "gate_failed":
        raise RelayError(
            "job_gate_failed",
            f"Job {job_id!r} failed mechanical safety gates; fix via `reply` or clean up with `revert` before reviewing",
        )
    _reject_ungated_worker_error(job)
    adapter, model, effort, use_binary = _resolve_reviewer(
        job, reviewer_backend, reviewer_model, reviewer_effort, allow_opaque, binary
    )
    effective_verify = list(verify_cmds) if verify_cmds is not None else list(job.get("verify_cmds") or [])
    exec_cwd = Path(job["cwd"]).resolve()
    store.acquire_slot(job_id, cwd=exec_cwd, role="reviewer", allow_globs=[])
    try:
        job = _reload_under_slot(store, job_id)
        if job["state"] == "gate_failed":
            raise RelayError(
                "job_gate_failed",
                f"Job {job_id!r} failed mechanical safety gates; fix via `reply` or clean up with `revert` before reviewing",
            )
        _reject_ungated_worker_error(job)
        tracked_on_event = attach_events_log(store.job_dir(job_id) / "events.jsonl", on_event)
        return _run_review_round(
            store, job, adapter, model, effort, use_binary, effective_verify, quiet, timeout, tracked_on_event
        )
    finally:
        store.release_slot(job_id, pid=os.getpid())
        _finalize_cancel_if_requested(store, job_id)
