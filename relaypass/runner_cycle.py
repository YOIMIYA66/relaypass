"""Independent review and automated worker/review cycles."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

from .adapters import get_adapter
from .core import DEFAULT_TIMEOUT_SECONDS, RelayError, build_reviewer_prompt, parse_turn_response
from .policy import (
    capture_snapshot,
    committed_files_between,
    evaluate_gate,
    format_verify_failure,
    git_diff_excerpt,
    run_verify_commands,
)
from .runner_common import (
    TERMINAL_STATES,
    PhaseEventCallback,
    _compact_payload,
    _emit_completed,
    _emit_fix_round_started,
    _emit_gate_checked,
    _emit_phase,
    _emit_review_completed,
    _emit_review_started,
    _emit_verification_completed,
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
    _set_cycle_state,
    _stop_if_budget_exceeded,
    _sync_worktree_patch,
    _without_completed,
)
from .runner_worker import reply_job, start_job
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
        model,
        effort,
        role="reviewer",
        allow_opaque=allow_opaque or bool(job.get("allow_opaque")),
        binary=use_binary,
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
        before,
        after,
        role="reviewer",
        forbid_commit=True,
        allow_non_git=bool(job.get("allow_non_git", False)),
        ignore_peer_globs=peer_globs,
    )
    if gate.touched_files:
        initial = job.get("initial_snapshot") or {}
        init_files = initial.get("files") or {}
        committed: set[str] = set()
        if not job.get("forbid_commit", True) and initial.get("head") and after.head and initial["head"] != after.head:
            committed = set(committed_files_between(exec_cwd, initial["head"], after.head))
        candidates = set(job.get("touched_files") or []) | set(gate.touched_files)
        job["touched_files"] = sorted(
            f for f in candidates if f in committed or init_files.get(f) != after.files.get(f)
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
    timeout: int, on_event: PhaseEventCallback | None,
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
    rdir = store.round_dir(job_id, round_index)
    prompt = build_reviewer_prompt(
        job["brief"],
        worker_report=_latest_worker_response(job),
        changed_files=touched,
        diff_excerpt=diff_excerpt,
        verify_cmds=effective_verify,
        deny_globs=deny_list,
        round_index=round_index,
    )
    _progress(quiet, f"reviewer round {round_index} ({adapter.name}/{resolved_model}) starting zero-context review...")
    try:
        _emit_review_started(on_event, job_id, round_index, adapter, resolved_model)
        result = _run_adapter_round(
            store,
            job_id,
            adapter,
            prompt=prompt,
            cwd=exec_cwd,
            role="reviewer",
            model=resolved_model,
            effort=resolved_effort,
            resume_session_id=None,
            round_dir=rdir,
            timeout=timeout,
            binary=use_binary,
            max_output_tokens=job.get("max_output_tokens"),
            max_model_request_retries=job.get("max_model_request_retries"),
        )
        after = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
        peer_after = store.peer_worker_allow_globs(job_id, cwd=exec_cwd)
        gate = _review_gate(store, job, exec_cwd, before, after, sorted(set(peer_before) | set(peer_after)))
        _emit_gate_checked(on_event, job_id, round_index, "reviewer", gate)
        parsed = parse_turn_response(result.response_text, role="reviewer")
        rec = _save_round_artifacts(
            rdir,
            prompt=prompt,
            result=result,
            parsed=parsed.to_dict(),
            gate=gate.to_dict(),
            kind="review",
            round_index=round_index,
        )
        job["rounds"].append(rec)
        job["credits_summary"] = _recompute_credits(job["rounds"])
        job["last_review"] = {
            "round_index": round_index,
            "backend": result.backend,
            "model": result.model,
            "effort": result.effort,
            "verdict": parsed.status,
            "inferred": parsed.inferred,
            "summary": parsed.summary,
            "question": parsed.question,
            "reason": parsed.reason,
            "gate_passed": gate.passed,
            "gate_violations": gate.violations,
            "report_path": rec["response_path"],
            "credits": result.credits,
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
    binary: str | None = None, on_event: PhaseEventCallback | None = None,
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
        return _run_review_round(store, job, adapter, model, effort, use_binary, effective_verify, quiet, timeout, on_event)
    finally:
        store.release_slot(job_id, pid=os.getpid())
        _finalize_cancel_if_requested(store, job_id)


def _begin_cycle(
    store: JobStore,
    *,
    cwd: Path | None,
    brief: str | None,
    resume_job_id: str | None,
    reply_message: str | None,
    backend: str | None,
    model: str | None,
    effort: str | None,
    reviewer_backend: str | None,
    reviewer_model: str | None,
    reviewer_effort: str | None,
    job_id: str | None,
    allow_globs: list[str] | None,
    deny_globs: list[str] | None,
    audit_logs: list[str] | None,
    verify_cmds: list[str] | None,
    forbid_commit: bool,
    allow_opaque: bool,
    allow_non_git: bool,
    enforce_verify: bool | None,
    review: bool | None,
    use_worktree: bool,
    quiet: bool,
    max_fixes: int,
    timeout: int,
    worker_binary: str | None,
    max_output_tokens: int | None,
    max_model_request_retries: int | None, on_event: PhaseEventCallback | None,
) -> tuple[dict[str, Any], str]:
    event_kwargs = {"on_event": on_event} if on_event is not None else {}
    if resume_job_id:
        if not reply_message or not reply_message.strip():
            raise RelayError("empty_message", "--resume-job requires --message/--message-file")
        step = reply_job(
            store,
            job_id=resume_job_id,
            message=reply_message,
            quiet=quiet,
            timeout=timeout,
            binary=worker_binary,
            **event_kwargs,
        )
        return step, resume_job_id
    if cwd is None or not brief or not brief.strip():
        raise RelayError("missing_cycle_args", "cycle requires either (--cwd and --brief) or (--resume-job and --message)")
    step = start_job(
        store,
        cwd=cwd,
        brief=brief,
        backend=backend,
        role="worker",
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
        enforce_verify=bool(enforce_verify),
        review=review,
        use_worktree=use_worktree,
        quiet=quiet,
        timeout=timeout,
        binary=worker_binary,
        max_output_tokens=max_output_tokens,
        max_model_request_retries=max_model_request_retries,
        reviewer_backend=reviewer_backend,
        reviewer_model=reviewer_model,
        reviewer_effort=reviewer_effort,
        max_fix_rounds=max_fixes,
        **event_kwargs,
    )
    return step, step["job_id"]


def _run_verification(
    store: JobStore, job_id: str, commands: list[str], quiet: bool, timeout: int, on_event: PhaseEventCallback | None,
) -> tuple[dict[str, Any], Any]:
    with store.hold_job(job_id, op="verify"):
        job = _reload_under_slot(store, job_id)
        _progress(quiet, f"verify gate running {len(commands)} command(s)...")
        _emit_phase(on_event, "verify_started", job_id=job_id, commands_count=len(commands))
        verify_result = run_verify_commands(Path(job["cwd"]), commands, timeout=min(timeout, 300))
        _emit_verification_completed(on_event, job_id, verify_result)
        last_round = (job.get("rounds") or [])[-1] if job.get("rounds") else None
        verify_path: str | None = None
        if last_round and last_round.get("artifacts_dir"):
            path = Path(last_round["artifacts_dir"]) / "verify.json"
            path.write_text(
                json.dumps(verify_result.to_dict(), indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            verify_path = str(path)
        job["last_verify"] = {
            "passed": verify_result.passed,
            "commands_count": len(verify_result.results),
            "failed_commands": [r["command"] for r in verify_result.results if not r["passed"]],
            "report_path": verify_path,
            "results": verify_result.results,
        }
        store.save_job(job)
    _progress(quiet, f"verify gate -> {'PASS' if verify_result.passed else 'FAIL'}")
    return job, verify_result


def _review_fix_prompt(job: dict[str, Any], attempt: int, max_fixes: int) -> str:
    review_info = job.get("last_review") or {}
    review_text = ""
    report_path = review_info.get("report_path")
    if report_path and Path(report_path).is_file():
        review_text = Path(report_path).read_text(encoding="utf-8", errors="replace")
    return (
        f"The independent reviewer returned FAIL (auto-fix attempt {attempt}/{max_fixes}).\n"
        "Address every real P0/P1 issue below at the root cause, re-run verification commands, "
        "and report concise evidence. If you disagree with a reviewer finding or hit ambiguity, "
        "stop with RELAY_STATUS: NEED_INPUT instead of guessing.\n\n"
        f"## Independent Review Findings\n{review_text[:10000]}"
    )


def _cycle_loop(
    store: JobStore,
    active_job_id: str,
    step: dict[str, Any],
    *,
    verify_cmds: list[str] | None,
    enforce_verify: bool | None,
    eff_review: bool,
    reviewer_backend: str | None,
    reviewer_model: str | None,
    reviewer_effort: str | None,
    allow_opaque: bool,
    quiet: bool,
    max_fixes: int,
    timeout: int,
    worker_binary: str | None,
    reviewer_binary: str | None,
    max_credits: float | None,
    max_cost_usd: float | None, on_event: PhaseEventCallback | None,
) -> dict[str, Any]:
    event_kwargs = {"on_event": on_event} if on_event is not None else {}
    if step["state"] != "awaiting_review":
        return step
    fix_attempts = 0
    while True:
        job = store.load_job(active_job_id)
        stopped = _stop_if_budget_exceeded(store, job, max_credits, max_cost_usd)
        if stopped is not None:
            return stopped
        effective_verify = list(verify_cmds) if verify_cmds else list(job.get("verify_cmds") or [])
        effective_enforce = bool(job.get("enforce_verify")) if enforce_verify is None else bool(enforce_verify)
        if effective_enforce and effective_verify:
            job, verify_result = _run_verification(store, active_job_id, effective_verify, quiet, timeout, on_event)
            if not verify_result.passed:
                if fix_attempts >= max_fixes or not job.get("native_session_id"):
                    return _set_cycle_state(store, active_job_id, "verify_failed")
                fix_attempts += 1
                fix_prompt = (
                    f"Mechanical pre-review verification FAILED (auto-fix attempt {fix_attempts}/{max_fixes}).\n"
                    "Fix the root cause of the failing verification command(s) below within your allowed files, "
                    "re-verify locally, and report concise evidence. If you hit ambiguity, stop with "
                    "RELAY_STATUS: NEED_INPUT.\n\n"
                    f"## Failing Verification Output\n{format_verify_failure(verify_result)}"
                )
                _emit_fix_round_started(on_event, active_job_id, fix_attempts, max_fixes, "verify_failed")
                step = reply_job(
                    store,
                    job_id=active_job_id,
                    message=fix_prompt,
                    quiet=quiet,
                    timeout=timeout,
                    binary=worker_binary,
                    **event_kwargs,
                )
                if step["state"] != "awaiting_review":
                    return step
                continue
        if not eff_review:
            return _set_cycle_state(store, active_job_id, "completed")
        review_result = review_job(
            store,
            job_id=active_job_id,
            reviewer_backend=reviewer_backend,
            reviewer_model=reviewer_model,
            reviewer_effort=reviewer_effort,
            verify_cmds=effective_verify or None,
            allow_opaque=allow_opaque,
            quiet=quiet,
            timeout=timeout,
            binary=reviewer_binary,
            **event_kwargs,
        )
        if review_result["state"] != "review_failed" or fix_attempts >= max_fixes:
            return review_result
        job = store.load_job(active_job_id)
        stopped = _stop_if_budget_exceeded(store, job, max_credits, max_cost_usd)
        if stopped is not None:
            return stopped
        if not job.get("native_session_id"):
            return review_result
        fix_attempts += 1
        _emit_fix_round_started(on_event, active_job_id, fix_attempts, max_fixes, "review_failed")
        step = reply_job(
            store,
            job_id=active_job_id,
            message=_review_fix_prompt(job, fix_attempts, max_fixes),
            quiet=quiet,
            timeout=timeout,
            binary=worker_binary,
            **event_kwargs,
        )
        if step["state"] != "awaiting_review":
            return step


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
    quiet: bool = False,
    max_fix_rounds: int | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    worker_binary: str | None = None,
    reviewer_binary: str | None = None,
    max_output_tokens: int | None = None,
    max_model_request_retries: int | None = None,
    max_credits: float | None = None,
    max_cost_usd: float | None = None, on_event: PhaseEventCallback | None = None,
) -> dict[str, Any]:
    step_on_event = _without_completed(on_event)
    for name, limit in (("max_credits", max_credits), ("max_cost_usd", max_cost_usd)):
        if limit is not None and (type(limit) not in (int, float) or not math.isfinite(limit) or limit <= 0):
            raise RelayError("invalid_args", f"{name} must be a finite number greater than zero")
    resume_job = store.load_job(resume_job_id) if resume_job_id else None
    eff_review = True if review is None else bool(review)
    if resume_job is not None:
        reviewer_backend = reviewer_backend if reviewer_backend is not None else resume_job.get("reviewer_backend")
        reviewer_model = reviewer_model if reviewer_model is not None else resume_job.get("reviewer_model")
        reviewer_effort = reviewer_effort if reviewer_effort is not None else resume_job.get("reviewer_effort")
        if review is None:
            eff_review = bool(resume_job.get("review", True))
        if max_fix_rounds is None:
            max_fix_rounds = resume_job.get("max_fix_rounds")
    max_fixes = max(0, int(max_fix_rounds)) if max_fix_rounds is not None else 1
    step, active_job_id = _begin_cycle(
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
        quiet=quiet,
        max_fixes=max_fixes,
        timeout=timeout,
        worker_binary=worker_binary,
        max_output_tokens=max_output_tokens,
        max_model_request_retries=max_model_request_retries,
        on_event=step_on_event,
    )
    if resume_job_id and step["state"] not in TERMINAL_STATES:
        with store.hold_job(active_job_id, op="update_cycle"):
            job = _reload_under_slot(store, active_job_id)
            job["reviewer_backend"] = reviewer_backend
            job["reviewer_model"] = reviewer_model
            job["reviewer_effort"] = reviewer_effort
            job["max_fix_rounds"] = max_fixes
            job["review"] = eff_review
            store.save_job(job)
    payload = _cycle_loop(
        store,
        active_job_id,
        step,
        verify_cmds=verify_cmds,
        enforce_verify=enforce_verify,
        eff_review=eff_review,
        reviewer_backend=reviewer_backend,
        reviewer_model=reviewer_model,
        reviewer_effort=reviewer_effort,
        allow_opaque=allow_opaque,
        quiet=quiet,
        max_fixes=max_fixes,
        timeout=timeout,
        worker_binary=worker_binary,
        reviewer_binary=reviewer_binary,
        max_credits=max_credits,
        max_cost_usd=max_cost_usd,
        on_event=step_on_event,
    )
    _emit_completed(on_event, active_job_id, "cycle", payload)
    return payload
