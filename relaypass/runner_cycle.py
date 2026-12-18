"""Independent review and automated worker/review cycles."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .adapters import get_adapter as get_adapter
from .core import DEFAULT_TIMEOUT_SECONDS, RelayError
from .policy import capture_snapshot as capture_snapshot, format_verify_failure, run_verify_commands
from . import runner_cycle_multi as _multi
from . import runner_cycle_review as _review
from . import runner_rereview as _rereview
from .runner_common import (
    TERMINAL_STATES, PhaseEventCallback, _compact_payload, _emit_completed, _emit_fix_round_started,
    _emit_phase, _emit_verification_completed, _progress, _reload_under_slot, _save_round_job,
    _set_cycle_state, _stop_if_budget_exceeded, _sync_worktree_patch, _without_completed, attach_events_log,
)
from .runner_cycle_review import (
    _latest_worker_response as _latest_worker_response, _resolve_reviewer as _resolve_reviewer,
    _review_gate as _review_gate, _review_state as _review_state, _run_review_round as _run_review_round,
)
from .runner_worker import reply_job, start_job
from .store import JobStore


def review_job(store: JobStore, **kwargs: Any) -> dict[str, Any]:
    # runner.py re-binds monkeypatched names into this module on every call; mirror them for the review code.
    _review.get_adapter = get_adapter
    _review.capture_snapshot = capture_snapshot
    _review._compact_payload = _compact_payload
    _review._save_round_job = _save_round_job
    _review._sync_worktree_patch = _sync_worktree_patch
    return _review.review_job(store, **kwargs)


def _begin_cycle(
    store: JobStore, *, cwd: Path | None, brief: str | None, resume_job_id: str | None,
    reply_message: str | None, backend: str | None, model: str | None, effort: str | None,
    reviewer_backend: str | None, reviewer_model: str | None, reviewer_effort: str | None,
    job_id: str | None, allow_globs: list[str] | None, deny_globs: list[str] | None,
    audit_logs: list[str] | None, verify_cmds: list[str] | None, forbid_commit: bool,
    allow_opaque: bool, allow_non_git: bool, enforce_verify: bool | None, review: bool | None,
    use_worktree: bool, worktree_mode: str | None, protect_default_branch: bool, quiet: bool,
    max_fixes: int, timeout: int, worker_binary: str | None, max_output_tokens: int | None,
    max_model_request_retries: int | None, max_files_changed: int | None, max_diff_lines: int | None,
    block_secrets: bool, on_event: PhaseEventCallback | None,
) -> tuple[dict[str, Any], str]:
    event_kwargs: dict[str, Any] = {"on_event": on_event} if on_event is not None else {}
    if resume_job_id:
        if not reply_message or not reply_message.strip():
            raise RelayError("empty_message", "--resume-job requires --message/--message-file")
        step = reply_job(
            store, job_id=resume_job_id, message=reply_message, quiet=quiet, timeout=timeout,
            binary=worker_binary, **event_kwargs,
        )
        return step, resume_job_id
    if cwd is None or not brief or not brief.strip():
        raise RelayError("missing_cycle_args", "cycle requires either (--cwd and --brief) or (--resume-job and --message)")
    extra_kwargs: dict[str, Any] = dict(event_kwargs)
    if max_files_changed is not None or max_diff_lines is not None or block_secrets:
        extra_kwargs.update(max_files_changed=max_files_changed, max_diff_lines=max_diff_lines, block_secrets=block_secrets)
    if worktree_mode is not None or protect_default_branch:
        extra_kwargs.update(worktree_mode=worktree_mode, protect_default_branch=protect_default_branch)
    step = start_job(
        store, cwd=cwd, brief=brief, backend=backend, role="worker", model=model, effort=effort, job_id=job_id,
        allow_globs=allow_globs, deny_globs=deny_globs, audit_logs=audit_logs, verify_cmds=verify_cmds,
        forbid_commit=forbid_commit, allow_opaque=allow_opaque, allow_non_git=allow_non_git,
        enforce_verify=bool(enforce_verify), review=review, use_worktree=use_worktree, quiet=quiet,
        timeout=timeout, binary=worker_binary, max_output_tokens=max_output_tokens,
        max_model_request_retries=max_model_request_retries, reviewer_backend=reviewer_backend,
        reviewer_model=reviewer_model, reviewer_effort=reviewer_effort, max_fix_rounds=max_fixes, **extra_kwargs,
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
            path.write_text(json.dumps(verify_result.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
            verify_path = str(path)
        job["last_verify"] = {
            "passed": verify_result.passed, "commands_count": len(verify_result.results),
            "failed_commands": [r["command"] for r in verify_result.results if not r["passed"]],
            "report_path": verify_path, "results": verify_result.results,
        }
        store.save_job(job)
    _progress(quiet, f"verify gate -> {'PASS' if verify_result.passed else 'FAIL'}")
    return job, verify_result


def _review_fix_prompt(job: dict[str, Any], attempt: int, max_fixes: int) -> str:
    review_info = job.get("last_review") or {}
    explicit = review_info.get("blocking_findings")
    blocking = (
        [item.strip() for item in explicit if isinstance(item, str) and item.strip()] if isinstance(explicit, list) else []
    )
    review_text = ""
    if not blocking:
        report_path = review_info.get("report_path")
        if report_path and Path(report_path).is_file():
            review_text = Path(report_path).read_text(encoding="utf-8", errors="replace")
        blocking = _rereview.extract_blocking_findings(review_text)
    if blocking:
        # Feed only blocking findings so fix rounds never burn turns on P3 advisories.
        findings = "\n".join(line if line.startswith(("-", "*", "+")) else f"- {line}" for line in blocking)
        instruction = (
            "Fix ONLY the blocking P0/P1/P2 defects below; do NOT spend turns refactoring "
            "or addressing non-blocking P3 advisory suggestions. "
        )
    else:
        findings = review_text[:10000]
        instruction = "Address every real P0/P1 issue below at the root cause. "
    return (
        f"The independent reviewer returned FAIL (auto-fix attempt {attempt}/{max_fixes}).\n"
        f"{instruction}Re-run verification commands and report concise evidence. "
        "If you disagree with a reviewer finding or hit ambiguity, "
        "stop with RELAY_STATUS: NEED_INPUT instead of guessing.\n\n"
        f"## Independent Review Findings\n{findings}"
    )


def _validate_cycle_budget(max_credits: float | None, max_cost_usd: float | None) -> None:
    for name, limit in (("max_credits", max_credits), ("max_cost_usd", max_cost_usd)):
        if limit is not None and (type(limit) not in (int, float) or not math.isfinite(limit) or limit <= 0):
            raise RelayError("invalid_args", f"{name} must be a finite number greater than zero")


def _backfilled_reviewer(
    resume_job: dict[str, Any] | None, reviewer_backend: str | None, reviewer_model: str | None,
    reviewer_effort: str | None,
) -> tuple[str | None, str | None, str | None]:
    if resume_job is None:
        return reviewer_backend, reviewer_model, reviewer_effort
    return (
        reviewer_backend if reviewer_backend is not None else resume_job.get("reviewer_backend"),
        reviewer_model if reviewer_model is not None else resume_job.get("reviewer_model"),
        reviewer_effort if reviewer_effort is not None else resume_job.get("reviewer_effort"),
    )


def _prepare_cycle_reviewers(
    reviewers: Sequence[dict[str, Any]] | None, reviewer_backend: str | None, reviewer_model: str | None,
    reviewer_effort: str | None, reviewer_binary: str | None,
) -> tuple[list[dict[str, Any]] | None, str | None, str | None, str | None, str | None]:
    if reviewers is None:
        return None, reviewer_backend, reviewer_model, reviewer_effort, reviewer_binary
    entries = _multi.normalize_reviewers(reviewers)
    if reviewer_backend is not None:
        raise RelayError("conflicting_args", "cannot combine reviewer_backend with reviewers")
    if len(entries) == 1:
        entry = entries[0]
        binary = entry["binary"] if entry["binary"] is not None else reviewer_binary
        return None, entry["backend"], entry["model"], entry["effort"], binary
    return entries, reviewer_backend, reviewer_model, reviewer_effort, reviewer_binary


def _call_cycle_review(
    store: JobStore, job_id: str, *, reviewers: Sequence[dict[str, Any]] | None,
    reviewer_backend: str | None, reviewer_model: str | None, reviewer_effort: str | None,
    verify_cmds: list[str] | None, allow_opaque: bool, quiet: bool, timeout: int,
    reviewer_binary: str | None, resume_reviewer: bool | None, fix_diff_excerpt: str | None,
    on_event: PhaseEventCallback | None,
) -> dict[str, Any]:
    if reviewers is not None:
        _multi.get_adapter = get_adapter
        _multi.capture_snapshot = capture_snapshot
        _multi._compact_payload = _compact_payload
        _multi._save_round_job = _save_round_job
        _multi._sync_worktree_patch = _sync_worktree_patch
        return _multi.review_job_multi(
            store, job_id=job_id, reviewers=reviewers, verify_cmds=verify_cmds,
            allow_opaque=allow_opaque, quiet=quiet, timeout=timeout, fix_diff_excerpt=fix_diff_excerpt,
            on_event=on_event,
        )
    return review_job(
        store, job_id=job_id, reviewer_backend=reviewer_backend, reviewer_model=reviewer_model,
        reviewer_effort=reviewer_effort, verify_cmds=verify_cmds, allow_opaque=allow_opaque,
        quiet=quiet, timeout=timeout, binary=reviewer_binary, resume_reviewer=resume_reviewer,
        fix_diff_excerpt=fix_diff_excerpt, on_event=on_event,
    )


def _cycle_loop(
    store: JobStore, active_job_id: str, step: dict[str, Any], *, verify_cmds: list[str] | None,
    enforce_verify: bool | None, eff_review: bool, reviewer_backend: str | None,
    reviewer_model: str | None, reviewer_effort: str | None, reviewers: Sequence[dict[str, Any]] | None,
    allow_opaque: bool, quiet: bool, max_fixes: int, timeout: int, worker_binary: str | None,
    reviewer_binary: str | None, max_credits: float | None, max_cost_usd: float | None,
    resume_reviewer: bool | None, on_event: PhaseEventCallback | None,
) -> dict[str, Any]:
    event_kwargs = {"on_event": on_event} if on_event is not None else {}
    if step["state"] != "awaiting_review":
        return step
    fix_attempts = 0
    pre_fix_texts: dict[str, str] | None = None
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
                    store, job_id=active_job_id, message=fix_prompt, quiet=quiet, timeout=timeout,
                    binary=worker_binary, **event_kwargs,
                )
                if step["state"] != "awaiting_review":
                    return step
                continue
        if not eff_review:
            return _set_cycle_state(store, active_job_id, "completed")
        fix_diff_excerpt: str | None = None
        if pre_fix_texts is not None:
            base_head = (job.get("initial_snapshot") or {}).get("head") if not job.get("forbid_commit", True) else None
            fix_diff_excerpt = _rereview.build_incremental_fix_diff(
                pre_fix_texts, Path(job["cwd"]), list(job.get("touched_files") or []), base_head=base_head
            )
            pre_fix_texts = None
        review_result = _call_cycle_review(
            store, active_job_id, reviewers=reviewers, reviewer_backend=reviewer_backend,
            reviewer_model=reviewer_model, reviewer_effort=reviewer_effort, verify_cmds=effective_verify or None,
            allow_opaque=allow_opaque, quiet=quiet, timeout=timeout, reviewer_binary=reviewer_binary,
            resume_reviewer=resume_reviewer, fix_diff_excerpt=fix_diff_excerpt, on_event=event_kwargs.get("on_event"),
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
        pre_fix_texts = _rereview.capture_text_files(Path(job["cwd"]), list(job.get("touched_files") or []))
        step = reply_job(
            store, job_id=active_job_id, message=_review_fix_prompt(job, fix_attempts, max_fixes),
            quiet=quiet, timeout=timeout, binary=worker_binary, **event_kwargs,
        )
        if step["state"] != "awaiting_review":
            return step


def _cycle_review_settings(
    resume_job: dict[str, Any] | None, review: bool | None, max_fix_rounds: int | None, reviewers_provided: bool = False
) -> tuple[bool, int]:
    explicit_false = review is False
    if resume_job is not None:
        if review is None:
            review = bool(resume_job.get("review", True))
        if max_fix_rounds is None:
            max_fix_rounds = resume_job.get("max_fix_rounds")
    eff_review = True if review is None else bool(review)
    if reviewers_provided and not explicit_false:
        eff_review = True
    return eff_review, (max(0, int(max_fix_rounds)) if max_fix_rounds is not None else 1)


def _suppress_step_completed(on_event: PhaseEventCallback | None) -> PhaseEventCallback:
    if on_event is not None:
        wrapped = _without_completed(on_event)
        assert wrapped is not None
        return wrapped

    def noop(_event: dict[str, Any]) -> None:
        return None

    noop._suppress_completed = True  # type: ignore[attr-defined]
    return noop


def run_cycle(
    store: JobStore, *, cwd: Path | None = None, brief: str | None = None, resume_job_id: str | None = None,
    reply_message: str | None = None, backend: str | None = None, model: str | None = None,
    effort: str | None = None, reviewer_backend: str | None = None, reviewer_model: str | None = None,
    reviewer_effort: str | None = None, reviewers: Sequence[dict[str, Any]] | None = None,
    job_id: str | None = None, allow_globs: list[str] | None = None, deny_globs: list[str] | None = None,
    audit_logs: list[str] | None = None, verify_cmds: list[str] | None = None, forbid_commit: bool = True,
    allow_opaque: bool = False, allow_non_git: bool = False, enforce_verify: bool | None = None,
    review: bool | None = None, use_worktree: bool = False, worktree_mode: str | None = None,
    protect_default_branch: bool = False, quiet: bool = False, max_fix_rounds: int | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS, worker_binary: str | None = None,
    reviewer_binary: str | None = None, max_output_tokens: int | None = None,
    max_model_request_retries: int | None = None, max_credits: float | None = None,
    max_cost_usd: float | None = None, max_files_changed: int | None = None,
    max_diff_lines: int | None = None, block_secrets: bool = False, resume_reviewer: bool | None = None,
    on_event: PhaseEventCallback | None = None,
) -> dict[str, Any]:
    step_on_event = _suppress_step_completed(on_event)
    _validate_cycle_budget(max_credits, max_cost_usd)
    prep = _prepare_cycle_reviewers(reviewers, reviewer_backend, reviewer_model, reviewer_effort, reviewer_binary)
    entries, reviewer_backend, reviewer_model, reviewer_effort, reviewer_binary = prep
    resume_job = store.load_job(resume_job_id) if resume_job_id else None
    reviewer_backend, reviewer_model, reviewer_effort = _backfilled_reviewer(
        resume_job, reviewer_backend, reviewer_model, reviewer_effort
    )
    eff_review, max_fixes = _cycle_review_settings(resume_job, review, max_fix_rounds, reviewers is not None)
    step, active_job_id = _begin_cycle(
        store, cwd=cwd, brief=brief, resume_job_id=resume_job_id, reply_message=reply_message,
        backend=backend, model=model, effort=effort, reviewer_backend=reviewer_backend,
        reviewer_model=reviewer_model, reviewer_effort=reviewer_effort, job_id=job_id,
        allow_globs=allow_globs, deny_globs=deny_globs, audit_logs=audit_logs, verify_cmds=verify_cmds,
        forbid_commit=forbid_commit, allow_opaque=allow_opaque, allow_non_git=allow_non_git,
        enforce_verify=enforce_verify, review=review, use_worktree=use_worktree, worktree_mode=worktree_mode,
        protect_default_branch=protect_default_branch, quiet=quiet, max_fixes=max_fixes, timeout=timeout,
        worker_binary=worker_binary, max_output_tokens=max_output_tokens,
        max_model_request_retries=max_model_request_retries, max_files_changed=max_files_changed,
        max_diff_lines=max_diff_lines, block_secrets=block_secrets, on_event=step_on_event,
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
    cycle_on_event = attach_events_log(store.job_dir(active_job_id) / "events.jsonl", on_event)
    loop_on_event = _without_completed(cycle_on_event)
    payload = _cycle_loop(
        store, active_job_id, step, verify_cmds=verify_cmds, enforce_verify=enforce_verify,
        eff_review=eff_review, reviewer_backend=reviewer_backend, reviewer_model=reviewer_model,
        reviewer_effort=reviewer_effort, reviewers=entries, allow_opaque=allow_opaque, quiet=quiet,
        max_fixes=max_fixes, timeout=timeout, worker_binary=worker_binary, reviewer_binary=reviewer_binary,
        max_credits=max_credits, max_cost_usd=max_cost_usd, resume_reviewer=resume_reviewer,
        on_event=loop_on_event,
    )
    _emit_completed(cycle_on_event, active_job_id, "cycle", payload)
    return payload
