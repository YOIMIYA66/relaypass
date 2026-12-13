"""Shared job-state, cancellation, and round-artifact helpers."""

from __future__ import annotations

import contextlib
import json
import sys
import threading
from pathlib import Path
from typing import Any, Callable, TextIO

from .core import RelayError, RoundResult, utc_now
from .policy import (
    WorkspaceSnapshot,
    capture_snapshot,
    committed_files_between,
    compute_delta,
    export_worktree_patch,
    filter_peer_delta,
    matches_any,
    remove_worktree,
)
from .process import cancel_file_scope, file_lock
from .store import JobStore

TERMINAL_STATES = frozenset({"accepted", "cancelled", "reverted"})
PhaseEventCallback = Callable[[dict[str, Any]], None]
PHASE_EVENTS = (
    "worker_started",
    "gate_checked",
    "verify_started",
    "verify_completed",
    "review_started",
    "review_completed",
    "fix_round_started",
    "completed",
)


def _emit_phase(
    on_event: PhaseEventCallback | None, event_type: str, **fields: Any
) -> dict[str, Any] | None:
    if on_event is None:
        return None
    event = {"ts": utc_now(), "event": event_type, **fields}
    on_event(event)
    return event


def _emit_worker_started(
    on_event: PhaseEventCallback | None, job: dict[str, Any], adapter: Any, round_index: int, resuming: bool
) -> None:
    _emit_phase(
        on_event, "worker_started", job_id=job["job_id"], round_index=round_index, role=job["role"],
        backend=adapter.name, model=job["model"], resuming=resuming,
    )


def _emit_gate_checked(
    on_event: PhaseEventCallback | None, job_id: str, round_index: int, role: str, gate: Any
) -> None:
    _emit_phase(
        on_event, "gate_checked", job_id=job_id, round_index=round_index, role=role,
        passed=bool(gate.passed), touched_count=len(gate.touched_files), violations_count=len(gate.violations),
    )


def _emit_verification_completed(on_event: PhaseEventCallback | None, job_id: str, verify_result: Any) -> None:
    _emit_phase(
        on_event, "verify_completed", job_id=job_id, passed=bool(verify_result.passed),
        commands_count=len(verify_result.results),
        failed_count=sum(1 for result in verify_result.results if not result["passed"]),
    )


def _emit_review_started(
    on_event: PhaseEventCallback | None,
    job_id: str,
    round_index: int,
    adapter: Any,
    model: str,
    *,
    resuming: bool = False,
) -> None:
    _emit_phase(
        on_event, "review_started", job_id=job_id, round_index=round_index, backend=adapter.name, model=model,
        resuming=bool(resuming),
    )


def _emit_review_completed(
    on_event: PhaseEventCallback | None, job_id: str, round_index: int, result: Any, parsed: Any, gate: Any
) -> None:
    _emit_phase(
        on_event, "review_completed", job_id=job_id, round_index=round_index, backend=result.backend,
        model=result.model, verdict=parsed.status, gate_passed=bool(gate.passed), duration_ms=result.duration_ms,
    )


def _emit_fix_round_started(
    on_event: PhaseEventCallback | None, job_id: str, attempt: int, max_fixes: int, reason: str
) -> None:
    _emit_phase(
        on_event, "fix_round_started", job_id=job_id, attempt=attempt, max_fixes=max_fixes, reason=reason
    )


def _emit_completed(
    on_event: PhaseEventCallback | None, job_id: str, operation: str, payload: dict[str, Any]
) -> None:
    _emit_phase(
        on_event, "completed", job_id=job_id, state=payload["state"], operation=operation,
        rounds_count=payload.get("rounds_count", 0),
    )


def _without_completed(on_event: PhaseEventCallback | None) -> PhaseEventCallback | None:
    if on_event is None:
        return None

    def forward(event: dict[str, Any]) -> None:
        if event.get("event") != "completed":
            on_event(event)

    forward._suppress_completed = True  # type: ignore[attr-defined]
    if hasattr(on_event, "_events_log_path"):
        forward._events_log_path = on_event._events_log_path  # type: ignore[attr-defined]
    return forward


def make_stderr_event_callback(stream: TextIO | None = None) -> PhaseEventCallback:
    output = stream or sys.stderr
    lock = threading.Lock()

    def write_event(event: dict[str, Any]) -> None:
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
        with lock:
            output.write(line)
            output.flush()

    return write_event


def _is_link_or_junction(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(is_junction is not None and is_junction())


def attach_events_log(events_path: Path, on_event: PhaseEventCallback | None = None) -> PhaseEventCallback:
    """Forward phase events to ``on_event`` and append each one as a JSON line to ``events_path``.

    Logging is best-effort: symlinked targets are refused and write failures never reach the job.
    """
    if getattr(on_event, "_events_log_path", None) == events_path:
        assert on_event is not None
        return on_event
    suppress_completed = bool(getattr(on_event, "_suppress_completed", False))
    lock = threading.Lock()

    def record(event: dict[str, Any]) -> None:
        if on_event is not None:
            on_event(event)
        if suppress_completed and event.get("event") == "completed":
            return
        with contextlib.suppress(OSError, TypeError, ValueError):
            line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
            with lock:
                if _is_link_or_junction(events_path) or _is_link_or_junction(events_path.parent):
                    return
                events_path.parent.mkdir(parents=True, exist_ok=True)
                with events_path.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write(line)

    record._events_log_path = events_path  # type: ignore[attr-defined]
    if suppress_completed:
        record._suppress_completed = True  # type: ignore[attr-defined]
    return record


def _nonfile_baseline(snap: WorkspaceSnapshot) -> dict[str, Any]:
    return {
        "cwd": snap.cwd,
        "is_git": snap.is_git,
        "head": snap.head,
        "audit_logs": snap.audit_logs,
        "index_flags": snap.index_flags,
        "exclude_hash": snap.exclude_hash,
        "config_hash": snap.config_hash,
    }


def _progress(quiet: bool, msg: str) -> None:
    if not quiet:
        sys.stderr.write(f"[relaypass] {msg}\n")
        sys.stderr.flush()


def _save_round_job(store: JobStore, job: dict[str, Any]) -> None:
    with file_lock(store.lock_path):
        with contextlib.suppress(Exception):
            persisted = store.load_job(job["job_id"]).get("cancellation")
            if persisted:
                job["cancellation"] = persisted
        store.save_job(job)


def _mark_error(
    store: JobStore, job: dict[str, Any], exc: BaseException, *, phase: str, update_session: bool = True
) -> None:
    job["last_error"] = (
        exc.to_dict()
        if isinstance(exc, RelayError)
        else {"code": "unexpected_error", "message": str(exc), "details": {}}
    )
    if update_session and isinstance(exc, RelayError):
        if "native_session_id" in exc.details:
            sid = exc.details.get("native_session_id")
        else:
            sid = (exc.details.get("parsed") or {}).get("session_id")
        if isinstance(sid, str) and sid:
            job["native_session_id"] = sid
    job["state"] = "error"
    job["last_error_phase"] = phase
    with contextlib.suppress(Exception):
        _save_round_job(store, job)


def _reject_ungated_worker_error(job: dict[str, Any]) -> None:
    if job.get("state") == "error" and job.get("last_error_phase") != "reviewer":
        raise RelayError(
            "job_worker_error_ungated",
            f"Job {job['job_id']!r} has an ungated worker-phase error; resume via `reply` to re-gate "
            "cumulatively or clean up via `revert` before reviewing",
        )


def _sync_worktree_patch(store: JobStore, job: dict[str, Any], exec_cwd: Path) -> None:
    if not job.get("use_worktree"):
        return
    patch_file = store.job_dir(job["job_id"]) / "changes.patch"
    touched = list(job.get("touched_files") or [])
    initial = job.get("initial_snapshot") or {}
    base_head = initial.get("head") if not job.get("forbid_commit", True) else None
    exported = export_worktree_patch(exec_cwd, touched, patch_file, base_head=base_head) if touched else None
    if exported is None:
        with contextlib.suppress(OSError):
            patch_file.unlink(missing_ok=True)
    job["patch_path"] = exported


def _record_partial_edits(
    store: JobStore,
    job: dict[str, Any],
    *,
    exec_cwd: Path,
    before: WorkspaceSnapshot,
    audit_list: list[str],
) -> None:
    deny_list = list(job.get("deny_globs") or [])
    with contextlib.suppress(Exception):
        after = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
        peer_globs = store.peer_worker_allow_globs(job["job_id"], cwd=exec_cwd)
        delta = filter_peer_delta(
            compute_delta(before, after),
            role=str(job.get("role") or "worker"),
            allow_globs=list(job.get("allow_globs") or []),
            deny_globs=deny_list,
            ignore_peer_globs=peer_globs,
        )
        initial = job.get("initial_snapshot") or {}
        init_files = initial.get("files") or {}
        committed: set[str] = set()
        if not job.get("forbid_commit", True) and initial.get("head") and after.head and initial["head"] != after.head:
            committed = set(
                filter_peer_delta(
                    committed_files_between(exec_cwd, initial["head"], after.head),
                    role=str(job.get("role") or "worker"),
                    allow_globs=list(job.get("allow_globs") or []),
                    deny_globs=deny_list,
                    ignore_peer_globs=peer_globs,
                )
            )
        candidates = set(job.get("touched_files") or []) | set(delta) | committed
        job["touched_files"] = sorted(
            f for f in candidates if f in committed or init_files.get(f) != after.files.get(f)
        )
        _sync_worktree_patch(store, job, exec_cwd)


def _set_cycle_state(store: JobStore, job_id: str, new_state: str) -> dict[str, Any]:
    with store.hold_job(job_id, op=new_state):
        job = _reload_under_slot(store, job_id)
        job["state"] = new_state
        store.save_job(job)
    return _compact_payload(job)


def _check_budget(job: dict[str, Any], max_credits: float | None, max_cost_usd: float | None) -> dict[str, Any] | None:
    summary = job.get("credits_summary") or {}
    total_credits, total_cost_usd = summary.get("total_credits"), summary.get("total_cost_usd")
    reason = None
    if max_credits is not None and total_credits is not None and total_credits >= max_credits:
        reason = "max_credits"
    elif max_cost_usd is not None and total_cost_usd is not None and total_cost_usd >= max_cost_usd:
        reason = "max_cost_usd"
    if reason is None:
        return None
    return {
        "exceeded": True, "reason": reason, "total_credits": total_credits, "max_credits": max_credits,
        "total_cost_usd": total_cost_usd, "max_cost_usd": max_cost_usd,
    }


def _stop_if_budget_exceeded(
    store: JobStore, job: dict[str, Any], max_credits: float | None, max_cost_usd: float | None
) -> dict[str, Any] | None:
    budget = _check_budget(job, max_credits, max_cost_usd)
    if budget is None:
        return None
    job["budget"] = budget
    store.save_job(job)
    _set_cycle_state(store, job["job_id"], "budget_exceeded")
    job["state"] = "budget_exceeded"
    return _compact_payload(job, extra={"budget": budget})


def _reject_cancelling(job: dict[str, Any]) -> None:
    if job["state"] == "cancelling":
        raise RelayError("job_cancelling", f"Job {job['job_id']!r} is cancelling; run `cancel` to finish teardown")


def _reload_under_slot(store: JobStore, job_id: str) -> dict[str, Any]:
    job = store.load_job(job_id)
    _reject_cancelling(job)
    if job["state"] in TERMINAL_STATES:
        raise RelayError("job_terminal", f"Job {job_id!r} is already {job['state']!r}")
    return job


def _run_adapter_round(store: JobStore, job_id: str, adapter: Any, **kwargs: Any) -> RoundResult:
    marker = store.cancel_marker_path(job_id)
    with cancel_file_scope(marker):
        result = adapter.run_round(**kwargs)
    if marker.exists():
        raise RelayError("job_cancelled", f"Job {job_id!r} was cancelled")
    return result


def _finish_cancellation(store: JobStore, job_id: str) -> dict[str, Any]:
    job = store.load_job(job_id)
    cancellation = dict(job.get("cancellation") or {})
    removed = None
    if job.get("use_worktree") and job.get("source_cwd") and job.get("worktree_path") and not cancellation.get("keep_worktree"):
        removed = remove_worktree(Path(job["source_cwd"]), Path(job["worktree_path"]))
    with file_lock(store.lock_path):
        job = store.load_job(job_id)
        cancellation.update(job.get("cancellation") or {})
        if removed is not None:
            cancellation["worktree_removed"] = removed
        cancellation["cancelled_at"] = utc_now()
        cancellation.pop("status", None)
        cancellation.pop("keep_worktree", None)
        job["state"] = "cancelled"
        job["cancellation"] = cancellation
        job["last_error"] = None
        job["last_error_phase"] = None
        store.save_job(job)
        with contextlib.suppress(OSError):
            store.cancel_marker_path(job_id).unlink(missing_ok=True)
    return _compact_payload(job, extra={"cancellation": cancellation})


def _finalize_cancel_if_requested(store: JobStore, job_id: str) -> dict[str, Any] | None:
    marker = store.cancel_marker_path(job_id)
    with file_lock(store.lock_path):
        if not marker.exists():
            return None
        job = store.load_job(job_id)
        if job.get("state") in TERMINAL_STATES:
            with contextlib.suppress(OSError):
                marker.unlink(missing_ok=True)
                return None
    return _finish_cancellation(store, job_id)


def _recompute_credits(rounds: list[dict[str, Any]]) -> dict[str, Any]:
    total_credits = 0.0
    has_credits = False
    total_cost_usd = 0.0
    has_cost = False
    by_model: dict[str, dict[str, Any]] = {}
    for r in rounds:
        key = f"{r.get('backend')}/{r.get('model')}"
        bucket = by_model.setdefault(key, {"rounds": 0, "credits": 0.0, "cost_usd": 0.0, "duration_ms": 0})
        bucket["rounds"] += 1
        bucket["duration_ms"] += int(r.get("duration_ms") or 0)
        c = r.get("credits")
        if isinstance(c, (int, float)) and not isinstance(c, bool):
            has_credits = True
            total_credits += float(c)
            bucket["credits"] = round(bucket["credits"] + float(c), 6)
        u = r.get("cost_usd")
        if isinstance(u, (int, float)) and not isinstance(u, bool):
            has_cost = True
            total_cost_usd += float(u)
            bucket["cost_usd"] = round(bucket["cost_usd"] + float(u), 6)
    return {
        "total_credits": round(total_credits, 6) if has_credits else None,
        "total_cost_usd": round(total_cost_usd, 6) if has_cost else None,
        "by_model": by_model,
    }


def _save_round_artifacts(
    round_dir: Path,
    *,
    prompt: str,
    result: RoundResult,
    parsed: dict[str, Any],
    gate: dict[str, Any],
    kind: str,
    round_index: int,
) -> dict[str, Any]:
    prompt_path = round_dir / "prompt.md"
    response_path = round_dir / "response.md"
    summary_path = round_dir / "summary.json"
    prompt_path.write_text(prompt, encoding="utf-8", newline="\n")
    response_path.write_text(result.response_text, encoding="utf-8", newline="\n")
    record = {
        "round_index": round_index,
        "kind": kind,
        "timestamp": utc_now(),
        "backend": result.backend,
        "model": result.model,
        "effort": result.effort,
        "role": result.role,
        "native_session_id": result.native_session_id,
        "exit_code": result.exit_code,
        "duration_ms": result.duration_ms,
        "credits": result.credits,
        "cost_usd": result.cost_usd,
        "num_turns": result.num_turns,
        "native_model_keys": result.native_model_keys,
        "verified_effort": result.verified_effort,
        "transcript_path": result.transcript_path,
        "warnings": result.warnings,
        "parsed": parsed,
        "gate": gate,
        "prompt_path": str(prompt_path),
        "response_path": str(response_path),
        "artifacts_dir": str(round_dir),
    }
    summary_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return record


def _gate_details(job: dict[str, Any]) -> dict[str, list[str]] | None:
    allow_globs = list(job.get("allow_globs") or [])
    if job["state"] != "gate_failed" or not allow_globs or job.get("role") == "readonly":
        return None
    deny_globs = list(job.get("deny_globs") or [])
    touched = sorted(job.get("touched_files") or [])

    def in_scope(path: str) -> bool:
        return matches_any(path, allow_globs) and not matches_any(path, deny_globs)

    return {
        "in_scope_files": [path for path in touched if in_scope(path)],
        "out_of_scope_files": [path for path in touched if not in_scope(path)],
    }


def _compact_payload(job: dict[str, Any], *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    rounds = job.get("rounds") or []
    last = rounds[-1] if rounds else None
    payload: dict[str, Any] = {
        "job_id": job["job_id"],
        "state": job["state"],
        "ready_for_final_review": job["state"] == "ready_for_final_review",
        "cwd": job["cwd"],
        "source_cwd": job.get("source_cwd"),
        "worktree_path": job.get("worktree_path"),
        "patch_path": job.get("patch_path"),
        "role": job["role"],
        "backend": job["backend"],
        "model": job["model"],
        "effort": job["effort"],
        "native_session_id": job.get("native_session_id"),
        "rounds_count": len(rounds),
        "touched_files": job.get("touched_files") or [],
        "credits_summary": job.get("credits_summary") or {},
        "last_round": (
            {
                "round_index": last["round_index"],
                "kind": last["kind"],
                "backend": last["backend"],
                "model": last["model"],
                "effort": last["effort"],
                "duration_ms": last["duration_ms"],
                "credits": last["credits"],
                "native_model_keys": last["native_model_keys"],
                "verified_effort": last["verified_effort"],
                "parsed": last["parsed"],
                "gate": last["gate"],
                "warnings": last["warnings"],
                "response_path": last["response_path"],
            }
            if last
            else None
        ),
        "last_verify": job.get("last_verify"),
        "last_review": job.get("last_review"),
        "last_error": job.get("last_error"),
    }
    gate_details = _gate_details(job)
    if gate_details is not None:
        payload["gate_details"] = gate_details
    if extra:
        payload.update(extra)
    return payload


def _state_from_worker_round(role: str, gate_passed: bool, parsed_status: str) -> str:
    if not gate_passed:
        return "gate_failed"
    if parsed_status == "NEED_INPUT":
        return "need_input"
    if parsed_status == "BLOCKED":
        return "blocked"
    return "completed" if role == "readonly" else "awaiting_review"
