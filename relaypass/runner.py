"""Core orchestration engine: start, bidirectional reply, independent review, and automated cycle."""

from __future__ import annotations

import contextlib
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .adapters import get_adapter, list_backends
from .core import (
    DEFAULT_TIMEOUT_SECONDS,
    RelayError,
    RoundResult,
    build_reviewer_prompt,
    build_worker_prompt,
    parse_turn_response,
    utc_now,
)
from .process import cancel_file_scope, file_lock
from .policy import (
    WorkspaceSnapshot,
    backup_pre_dirty_files,
    capture_snapshot,
    committed_files_between,
    compute_delta,
    create_worktree,
    evaluate_gate,
    export_worktree_patch,
    filter_peer_delta,
    find_nonfile_drift,
    format_verify_failure,
    git_diff_excerpt,
    remove_worktree,
    revert_touched_files,
    run_verify_commands,
)
from .store import JobStore

TERMINAL_STATES = frozenset({"accepted", "cancelled", "reverted"})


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
            if persisted: job["cancellation"] = persisted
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
        # Keep the crashed round's session so reply/cycle --resume-job can continue it.
        # An explicit native_session_id key (even None) means the adapter already validated
        # the ID; never fall back to the raw parsed value in that case.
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
    """Refresh changes.patch for worktree jobs, removing stale patches when cumulative diff is empty."""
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
    """Record partial edits so revert/resume still see them before the job enters a terminal state (accepted/cancelled/reverted)."""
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
    """Transition job state under the per-job slot lock without overwriting a concurrent terminal state."""
    with store.hold_job(job_id, op=new_state):
        job = _reload_under_slot(store, job_id)
        job["state"] = new_state
        store.save_job(job)
    return _compact_payload(job)


def _reject_cancelling(job: dict[str, Any]) -> None:
    if job["state"] == "cancelling":
        raise RelayError("job_cancelling", f"Job {job['job_id']!r} is cancelling; run `cancel` to finish teardown")


def _reload_under_slot(store: JobStore, job_id: str) -> dict[str, Any]:
    # Re-read once this process owns the slot: a concurrent cancel/revert may have finalized the job in between.
    job = store.load_job(job_id); _reject_cancelling(job)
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
    cancellation = dict(job.get("cancellation") or {}); removed = None
    if job.get("use_worktree") and job.get("source_cwd") and job.get("worktree_path") and not cancellation.get("keep_worktree"):
        removed = remove_worktree(Path(job["source_cwd"]), Path(job["worktree_path"]))
    with file_lock(store.lock_path):
        job = store.load_job(job_id)
        cancellation.update(job.get("cancellation") or {})
        if removed is not None: cancellation["worktree_removed"] = removed
        cancellation["cancelled_at"] = utc_now()
        cancellation.pop("status", None); cancellation.pop("keep_worktree", None)
        job["state"] = "cancelled"; job["cancellation"] = cancellation
        job["last_error"] = None; job["last_error_phase"] = None
        store.save_job(job)
        with contextlib.suppress(OSError): store.cancel_marker_path(job_id).unlink(missing_ok=True)
    return _compact_payload(job, extra={"cancellation": cancellation})


def _finalize_cancel_if_requested(store: JobStore, job_id: str) -> dict[str, Any] | None:
    """Consume a pending cancel marker under the store lock; cancel_job writes it under the same lock."""
    marker = store.cancel_marker_path(job_id)
    with file_lock(store.lock_path):
        if not marker.exists():
            return None
        job = store.load_job(job_id)
        if job.get("state") in TERMINAL_STATES:
            with contextlib.suppress(OSError): marker.unlink(missing_ok=True); return None
    return _finish_cancellation(store, job_id)


def probe_backends(names: list[str] | None = None, *, binaries: dict[str, str] | None = None) -> dict[str, Any]:
    """Probe installed official CLI backends and report availability, versions, and models."""
    targets, bins = names or list_backends(include_fake=False), binaries or {}
    adapters = [(name, get_adapter(name)) for name in targets]
    if len(adapters) > 1:
        with ThreadPoolExecutor(max_workers=min(len(adapters), 16)) as pool:
            futures = [pool.submit(adapter.probe, binary=bins.get(name)) for name, adapter in adapters]
            return {"probed_at": utc_now(), "backends": dict(zip(targets, (f.result() for f in futures)))}
    return {"probed_at": utc_now(), "backends": {name: adapter.probe(binary=bins.get(name)) for name, adapter in adapters}}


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
    quiet: bool = False,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    binary: str | None = None,
    max_output_tokens: int | None = None,
    max_model_request_retries: int | None = None,
    reviewer_backend: str | None = None,
    reviewer_model: str | None = None,
    reviewer_effort: str | None = None,
    max_fix_rounds: int | None = None,
) -> dict[str, Any]:
    """Start a new delegated job (worker or readonly) with mechanical pre/post gates."""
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
        model,
        effort,
        role=role,
        allow_opaque=allow_opaque,
        binary=binary,
    )

    allow_list = list(allow_globs or [])
    deny_list = list(deny_globs or [])
    audit_list = list(audit_logs or [])
    verify_list = list(verify_cmds or [])

    jid = store.validate_job_id(job_id) if job_id else store.make_job_id(f"{backend}-{role}")
    if store.job_file(jid).exists():
        raise RelayError("job_exists", f"Job {jid!r} already exists in {store.jobs_dir}")
    marker = store.cancel_marker_path(jid)
    with contextlib.suppress(OSError):
        marker.unlink(missing_ok=True)
    worktree_info: dict[str, str] | None = None
    exec_cwd = source_cwd
    if use_worktree:
        wt_path = store.root / "worktrees" / jid
        worktree_info = create_worktree(source_cwd, wt_path)
        exec_cwd = Path(worktree_info["worktree_path"])
        _progress(quiet, f"created isolated worktree at {exec_cwd}")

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
        if not use_worktree and before.files:
            backup_pre_dirty_files(exec_cwd, before, backup_dir)
        job: dict[str, Any] = {
            "job_id": jid,
            "created_at": utc_now(),
            "updated_at": utc_now(),
            "state": "running",
            "cwd": str(exec_cwd),
            "source_cwd": str(source_cwd) if worktree_info else None,
            "worktree_path": worktree_info["worktree_path"] if worktree_info else None,
            "use_worktree": bool(worktree_info),
            "patch_path": None,
            "backup_dir": str(backup_dir) if (not use_worktree and before.files) else None,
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
        store.create_job(job)
        job_created = True

        round_index = 1
        rdir = store.round_dir(jid, round_index)
        wrapped_prompt = build_worker_prompt(
            brief,
            allow_globs=allow_list if role == "worker" else [],
            deny_globs=deny_list,
            forbid_commit=forbid_commit,
            audit_logs=audit_list,
            round_index=round_index,
            is_reply=False,
        )
        _progress(quiet, f"{role} round {round_index} ({adapter.name}/{resolved_model}) starting job={jid}...")
        try:
            result = _run_adapter_round(
                store,
                jid,
                adapter,
                prompt=wrapped_prompt,
                cwd=exec_cwd,
                role=role,
                model=resolved_model,
                effort=resolved_effort,
                resume_session_id=None,
                round_dir=rdir,
                timeout=timeout,
                binary=binary,
                max_output_tokens=max_output_tokens,
                max_model_request_retries=max_model_request_retries,
            )

            after = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
            peer_after = store.peer_worker_allow_globs(jid, cwd=exec_cwd)
            peer_globs = sorted(set(peer_before) | set(peer_after))
            touched = filter_peer_delta(
                compute_delta(before, after),
                role=role,
                allow_globs=allow_list,
                deny_globs=deny_list,
                ignore_peer_globs=peer_globs,
            )
            if not forbid_commit and before.head and after.head and before.head != after.head:
                touched = sorted(
                    set(touched)
                    | set(
                        filter_peer_delta(
                            committed_files_between(exec_cwd, before.head, after.head),
                            role=role,
                            allow_globs=allow_list,
                            deny_globs=deny_list,
                            ignore_peer_globs=peer_globs,
                        )
                    )
                )
            gate = evaluate_gate(
                before,
                after,
                role=role,
                allow_globs=allow_list,
                deny_globs=deny_list,
                forbid_commit=forbid_commit,
                allow_non_git=allow_non_git,
                touched_override=touched,
            )
            parsed = parse_turn_response(result.response_text, role=role)
            rec = _save_round_artifacts(
                rdir,
                prompt=wrapped_prompt,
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

        cred_s = f", {result.credits:.3f} credits" if isinstance(result.credits, (int, float)) else ""
        _progress(
            quiet,
            f"{role} round {round_index} done ({result.duration_ms / 1000:.1f}s{cred_s}) -> "
            f"status={parsed.status}, gate={'PASS' if gate.passed else 'FAIL'} ({len(gate.touched_files)} files)",
        )
        return _finalize_cancel_if_requested(store, jid) or _compact_payload(job)
    except BaseException:
        # The worktree only belongs to the job once its record exists; never orphan a half-created one.
        if worktree_info and not job_created:
            with contextlib.suppress(Exception):
                remove_worktree(source_cwd, Path(worktree_info["worktree_path"]))
        raise
    finally:
        store.release_slot(jid, pid=os.getpid())
        _finalize_cancel_if_requested(store, jid)


def reply_job(
    store: JobStore,
    *,
    job_id: str,
    message: str,
    quiet: bool = False,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    binary: str | None = None,
) -> dict[str, Any]:
    """Continue an existing delegated job in its exact native session (bidirectional multi-turn)."""
    if not (message or "").strip():
        raise RelayError("empty_message", "Reply message cannot be empty")
    job = store.load_job(job_id); _reject_cancelling(job)
    if job["state"] in TERMINAL_STATES:
        raise RelayError("job_terminal", f"Job {job_id!r} is already {job['state']!r} and cannot be resumed")
    sid = job.get("native_session_id")
    if not sid:
        raise RelayError(
            "session_unresumable",
            f"Job {job_id!r} has no recorded native_session_id; cannot resume",
        )

    resolved_cwd = Path(job["cwd"]).resolve()
    role = job["role"]
    adapter = get_adapter(job["backend"])
    allow_list = list(job.get("allow_globs") or [])
    deny_list = list(job.get("deny_globs") or [])
    audit_list = list(job.get("audit_logs") or [])
    forbid_commit = bool(job.get("forbid_commit", True))
    allow_non_git = bool(job.get("allow_non_git", False))
    use_binary = binary or job.get("binary")

    store.acquire_slot(job_id, cwd=resolved_cwd, role=role, allow_globs=allow_list)
    try:
        job = _reload_under_slot(store, job_id)
        sid = job.get("native_session_id")
        if not sid:
            raise RelayError(
                "session_unresumable",
                f"Job {job_id!r} has no recorded native_session_id; cannot resume",
            )
        resolved_cwd = Path(job["cwd"]).resolve()
        role = job["role"]
        adapter = get_adapter(job["backend"])
        allow_list = list(job.get("allow_globs") or [])
        deny_list = list(job.get("deny_globs") or [])
        audit_list = list(job.get("audit_logs") or [])
        forbid_commit = bool(job.get("forbid_commit", True))
        allow_non_git = bool(job.get("allow_non_git", False))
        use_binary = binary or job.get("binary")
        peer_before = store.peer_worker_allow_globs(job_id, cwd=resolved_cwd)
        before = capture_snapshot(resolved_cwd, audit_logs=audit_list, deny_globs=deny_list)
        raw_init = job.get("initial_snapshot")
        prev_state = job["state"]
        if prev_state not in ("gate_failed", "error"):
            job["gate_baseline"] = _nonfile_baseline(before)
        elif not job.get("gate_baseline"):
            job["gate_baseline"] = raw_init or _nonfile_baseline(before)
        nonfile_snap = WorkspaceSnapshot.from_dict(job["gate_baseline"])
        job["state"] = "running"
        _save_round_job(store, job)

        round_index = len(job.get("rounds") or []) + 1
        rdir = store.round_dir(job_id, round_index)
        wrapped_prompt = build_worker_prompt(
            message,
            allow_globs=allow_list if role == "worker" else [],
            deny_globs=deny_list,
            forbid_commit=forbid_commit,
            audit_logs=audit_list,
            round_index=round_index,
            is_reply=True,
        )
        _progress(quiet, f"{role} round {round_index} ({adapter.name}/{job['model']}) resuming session={sid[:8]}...")
        try:
            result = _run_adapter_round(
                store,
                job_id,
                adapter,
                prompt=wrapped_prompt,
                cwd=resolved_cwd,
                role=role,
                model=job["model"],
                effort=job.get("effort"),
                resume_session_id=sid,
                round_dir=rdir,
                timeout=timeout,
                binary=use_binary,
                max_output_tokens=job.get("max_output_tokens"),
                max_model_request_retries=job.get("max_model_request_retries"),
            )

            after = capture_snapshot(resolved_cwd, audit_logs=audit_list, deny_globs=deny_list)
            peer_after = store.peer_worker_allow_globs(job_id, cwd=resolved_cwd)
            round_delta = filter_peer_delta(
                compute_delta(before, after),
                role=role,
                allow_globs=allow_list,
                deny_globs=deny_list,
                ignore_peer_globs=sorted(set(peer_before) | set(peer_after)),
            )
            init_snap = WorkspaceSnapshot.from_dict(raw_init) if isinstance(raw_init, dict) and raw_init else before
            committed: set[str] = set()
            if not forbid_commit and init_snap.head and after.head and init_snap.head != after.head:
                committed = set(
                    filter_peer_delta(
                        committed_files_between(resolved_cwd, init_snap.head, after.head),
                        role=role,
                        allow_globs=allow_list,
                        deny_globs=deny_list,
                        ignore_peer_globs=sorted(set(peer_before) | set(peer_after)),
                    )
                )
            candidates = set(job.get("touched_files") or []) | set(round_delta) | committed
            cumulative = sorted(
                f for f in candidates if f in committed or init_snap.files.get(f) != after.files.get(f)
            )
            # Keep cumulative file scope against initial_snapshot; non-file state uses the pinned
            # gate_baseline so clean-turn human git operations pass without laundering failures.
            gate = evaluate_gate(
                nonfile_snap,
                after,
                role=role,
                allow_globs=allow_list,
                deny_globs=deny_list,
                forbid_commit=forbid_commit,
                allow_non_git=allow_non_git,
                touched_override=cumulative,
            )
            parsed = parse_turn_response(result.response_text, role=role)
            rec = _save_round_artifacts(
                rdir,
                prompt=wrapped_prompt,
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

        cred_s = f", {result.credits:.3f} credits" if isinstance(result.credits, (int, float)) else ""
        _progress(
            quiet,
            f"{role} round {round_index} done ({result.duration_ms / 1000:.1f}s{cred_s}) -> "
            f"status={parsed.status}, gate={'PASS' if gate.passed else 'FAIL'} ({len(gate.touched_files)} files)",
        )
        return _finalize_cancel_if_requested(store, job_id) or _compact_payload(job)
    finally:
        store.release_slot(job_id, pid=os.getpid())
        _finalize_cancel_if_requested(store, job_id)


def _latest_worker_response(job: dict[str, Any]) -> str:
    for r in reversed(job.get("rounds") or []):
        if r.get("kind") in ("worker", "readonly"):
            rp = r.get("response_path")
            if rp and Path(rp).is_file():
                return Path(rp).read_text(encoding="utf-8", errors="replace")
            return str((r.get("parsed") or {}).get("summary") or "")
    return ""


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
) -> dict[str, Any]:
    """Run a fresh, zero-context, read-only independent reviewer over a job's current diff."""
    job = store.load_job(job_id); _reject_cancelling(job)
    if job["state"] in TERMINAL_STATES:
        raise RelayError("job_terminal", f"Job {job_id!r} is already {job['state']!r}")
    if job["state"] == "gate_failed":
        raise RelayError(
            "job_gate_failed",
            f"Job {job_id!r} failed mechanical safety gates; fix via `reply` or clean up with `revert` before reviewing",
        )
    _reject_ungated_worker_error(job)

    resolved_cwd = Path(job["cwd"]).resolve()
    stored_rev_backend = job.get("reviewer_backend") or job["backend"]
    rev_backend_name = reviewer_backend or stored_rev_backend
    same_rev_backend = reviewer_backend is None or rev_backend_name == stored_rev_backend
    reviewer_model = (
        reviewer_model
        if reviewer_model is not None
        else (job.get("reviewer_model") if same_rev_backend else None)
    )
    reviewer_effort = (
        reviewer_effort
        if reviewer_effort is not None
        else (job.get("reviewer_effort") if same_rev_backend else None)
    )
    use_binary = binary
    if use_binary is None and rev_backend_name == job["backend"]:
        use_binary = job.get("binary")
    adapter = get_adapter(rev_backend_name)
    resolved_model, resolved_effort = adapter.resolve_model(
        reviewer_model,
        reviewer_effort,
        role="reviewer",
        allow_opaque=allow_opaque or bool(job.get("allow_opaque")),
        binary=use_binary,
    )
    audit_list = list(job.get("audit_logs") or [])
    deny_list = list(job.get("deny_globs") or [])
    allow_non_git = bool(job.get("allow_non_git", False))
    effective_verify = list(verify_cmds) if verify_cmds is not None else list(job.get("verify_cmds") or [])

    store.acquire_slot(job_id, cwd=resolved_cwd, role="reviewer", allow_globs=[])
    try:
        job = _reload_under_slot(store, job_id)
        if job["state"] == "gate_failed":
            raise RelayError(
                "job_gate_failed",
                f"Job {job_id!r} failed mechanical safety gates; fix via `reply` or clean up with `revert` before reviewing",
            )
        _reject_ungated_worker_error(job)
        peer_before = store.peer_worker_allow_globs(job_id, cwd=resolved_cwd)
        before = capture_snapshot(resolved_cwd, audit_logs=audit_list, deny_globs=deny_list)
        touched = list(job.get("touched_files") or [])
        initial_head = (job.get("initial_snapshot") or {}).get("head")
        base_head = initial_head if not job.get("forbid_commit", True) else None
        diff_excerpt = git_diff_excerpt(resolved_cwd, touched, base_head=base_head)
        worker_report = _latest_worker_response(job)

        round_index = len(job.get("rounds") or []) + 1
        rdir = store.round_dir(job_id, round_index)
        review_prompt = build_reviewer_prompt(
            job["brief"],
            worker_report=worker_report,
            changed_files=touched,
            diff_excerpt=diff_excerpt,
            verify_cmds=effective_verify,
            deny_globs=deny_list,
            round_index=round_index,
        )

        _progress(quiet, f"reviewer round {round_index} ({adapter.name}/{resolved_model}) starting zero-context review...")
        try:
            result = _run_adapter_round(
                store,
                job_id,
                adapter,
                prompt=review_prompt,
                cwd=resolved_cwd,
                role="reviewer",
                model=resolved_model,
                effort=resolved_effort,
                resume_session_id=None,  # Strictly zero-context fresh review!
                round_dir=rdir,
                timeout=timeout,
                binary=use_binary,
                max_output_tokens=job.get("max_output_tokens"),
                max_model_request_retries=job.get("max_model_request_retries"),
            )

            after = capture_snapshot(resolved_cwd, audit_logs=audit_list, deny_globs=deny_list)
            peer_after = store.peer_worker_allow_globs(job_id, cwd=resolved_cwd)
            gate = evaluate_gate(
                before,
                after,
                role="reviewer",
                forbid_commit=True,
                allow_non_git=allow_non_git,
                ignore_peer_globs=sorted(set(peer_before) | set(peer_after)),
            )
            if gate.touched_files:
                initial = job.get("initial_snapshot") or {}
                init_files = initial.get("files") or {}
                committed: set[str] = set()
                if not job.get("forbid_commit", True) and initial.get("head") and after.head and initial["head"] != after.head:
                    committed = set(committed_files_between(resolved_cwd, initial["head"], after.head))
                candidates = set(job.get("touched_files") or []) | set(gate.touched_files)
                job["touched_files"] = sorted(
                    f for f in candidates if f in committed or init_files.get(f) != after.files.get(f)
                )
                _sync_worktree_patch(store, job, resolved_cwd)
            parsed = parse_turn_response(result.response_text, role="reviewer")
            rec = _save_round_artifacts(
                rdir,
                prompt=review_prompt,
                result=result,
                parsed=parsed.to_dict(),
                gate=gate.to_dict(),
                kind="review",
                round_index=round_index,
            )

            if not gate.passed:
                new_state = "gate_failed"
            elif parsed.status == "PASS":
                new_state = "ready_for_final_review"
            elif parsed.status == "NEED_INPUT":
                new_state = "need_input"
            elif parsed.status == "BLOCKED":
                new_state = "blocked"
            else:
                new_state = "review_failed"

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
            job["state"] = new_state
            job["last_error"] = None
            job["last_error_phase"] = None
            _save_round_job(store, job)
        except BaseException as exc:
            finalized = _finalize_cancel_if_requested(store, job_id)
            if finalized is not None:
                return finalized
            # A fresh reviewer session must never replace the worker's resumable session.
            _record_partial_edits(store, job, exec_cwd=resolved_cwd, before=before, audit_list=audit_list)
            _mark_error(store, job, exc, phase="reviewer", update_session=False)
            raise

        cred_s = f", {result.credits:.3f} credits" if isinstance(result.credits, (int, float)) else ""
        _progress(
            quiet,
            f"reviewer round {round_index} done ({result.duration_ms / 1000:.1f}s{cred_s}) -> "
            f"verdict={parsed.status}, gate={'PASS' if gate.passed else 'FAIL'}",
        )
        return _finalize_cancel_if_requested(store, job_id) or _compact_payload(job)
    finally:
        store.release_slot(job_id, pid=os.getpid())
        _finalize_cancel_if_requested(store, job_id)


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
) -> dict[str, Any]:
    """Compose worker, mechanical gates, optional verification, optional review, and auto-fix.

    Start a fresh job (`cwd` + `brief`) or resume a paused job (`resume_job_id` + `reply_message`)
    after answering `NEED_INPUT`; verification and independent review are independently optional.
    """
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

    if resume_job_id:
        if not (reply_message or "").strip():
            raise RelayError("empty_message", "--resume-job requires --message/--message-file")
        step = reply_job(
            store,
            job_id=resume_job_id,
            message=reply_message,
            quiet=quiet,
            timeout=timeout,
            binary=worker_binary,
        )
        active_job_id = resume_job_id
    else:
        if cwd is None or not (brief or "").strip():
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
            review=True if review is None else bool(review),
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
        )
        active_job_id = step["job_id"]
    if resume_job_id and step["state"] not in TERMINAL_STATES:
        with store.hold_job(active_job_id, op="update_cycle"):
            job = _reload_under_slot(store, active_job_id)
            job["reviewer_backend"] = reviewer_backend
            job["reviewer_model"] = reviewer_model
            job["reviewer_effort"] = reviewer_effort
            job["max_fix_rounds"] = max_fixes
            job["review"] = eff_review
            store.save_job(job)

    if step["state"] != "awaiting_review":
        return step

    fix_attempts = 0
    while True:
        job = store.load_job(active_job_id)
        eff_verify_cmds = list(verify_cmds) if verify_cmds else list(job.get("verify_cmds") or [])
        # None means "not explicitly overridden": defer to the job's stored setting on resume.
        eff_enforce = bool(job.get("enforce_verify")) if enforce_verify is None else bool(enforce_verify)

        # Optional mechanical pre-review verification gate: fail fast before spending reviewer credits.
        if eff_enforce and eff_verify_cmds:
            with store.hold_job(active_job_id, op="verify"):
                job = _reload_under_slot(store, active_job_id)
                _progress(quiet, f"verify gate running {len(eff_verify_cmds)} command(s)...")
                vr = run_verify_commands(Path(job["cwd"]), eff_verify_cmds, timeout=min(timeout, 300))
                last_round = (job.get("rounds") or [])[-1] if job.get("rounds") else None
                verify_path: str | None = None
                if last_round and last_round.get("artifacts_dir"):
                    vp = Path(last_round["artifacts_dir"]) / "verify.json"
                    vp.write_text(json.dumps(vr.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
                    verify_path = str(vp)
                job["last_verify"] = {
                    "passed": vr.passed,
                    "commands_count": len(vr.results),
                    "failed_commands": [r["command"] for r in vr.results if not r["passed"]],
                    "report_path": verify_path,
                    "results": vr.results,
                }
                store.save_job(job)
            _progress(quiet, f"verify gate -> {'PASS' if vr.passed else 'FAIL'}")

            if not vr.passed:
                if fix_attempts >= max_fixes or not job.get("native_session_id"):
                    return _set_cycle_state(store, active_job_id, "verify_failed")
                fix_attempts += 1
                fix_prompt = (
                    f"Mechanical pre-review verification FAILED (auto-fix attempt {fix_attempts}/{max_fixes}).\n"
                    "Fix the root cause of the failing verification command(s) below within your allowed files, "
                    "re-verify locally, and report concise evidence. If you hit ambiguity, stop with "
                    "RELAY_STATUS: NEED_INPUT.\n\n"
                    f"## Failing Verification Output\n{format_verify_failure(vr)}"
                )
                step = reply_job(
                    store,
                    job_id=active_job_id,
                    message=fix_prompt,
                    quiet=quiet,
                    timeout=timeout,
                    binary=worker_binary,
                )
                if step["state"] != "awaiting_review":
                    return step
                continue

        if not eff_review:
            return _set_cycle_state(store, active_job_id, "completed")

        rev = review_job(
            store,
            job_id=active_job_id,
            reviewer_backend=reviewer_backend,
            reviewer_model=reviewer_model,
            reviewer_effort=reviewer_effort,
            verify_cmds=eff_verify_cmds or None,
            allow_opaque=allow_opaque,
            quiet=quiet,
            timeout=timeout,
            binary=reviewer_binary,
        )
        if rev["state"] != "review_failed":
            return rev

        if fix_attempts >= max_fixes:
            return rev

        job = store.load_job(active_job_id)
        if not job.get("native_session_id"):
            return rev

        review_info = job.get("last_review") or {}
        review_text = ""
        rp = review_info.get("report_path")
        if rp and Path(rp).is_file():
            review_text = Path(rp).read_text(encoding="utf-8", errors="replace")

        fix_attempts += 1
        fix_prompt = (
            f"The independent reviewer returned FAIL (auto-fix attempt {fix_attempts}/{max_fixes}).\n"
            "Address every real P0/P1 issue below at the root cause, re-run verification commands, "
            "and report concise evidence. If you disagree with a reviewer finding or hit ambiguity, "
            "stop with RELAY_STATUS: NEED_INPUT instead of guessing.\n\n"
            f"## Independent Review Findings\n{review_text[:10000]}"
        )
        step = reply_job(
            store,
            job_id=active_job_id,
            message=fix_prompt,
            quiet=quiet,
            timeout=timeout,
            binary=worker_binary,
        )
        if step["state"] != "awaiting_review":
            return step


def accept_job(store: JobStore, *, job_id: str, note: str = "", keep_worktree: bool = False) -> dict[str, Any]:
    with store.hold_job(job_id, op="accept"):
        job = store.load_job(job_id)
        wt_removed = False
        if job.get("use_worktree") and job.get("source_cwd") and job.get("worktree_path") and not keep_worktree:
            wt_removed = remove_worktree(Path(job["source_cwd"]), Path(job["worktree_path"]))
        job["state"] = "accepted"
        job["acceptance"] = {"accepted_at": utc_now(), "note": note.strip(), "worktree_removed": wt_removed}
        store.save_job(job)
    return _compact_payload(job, extra={"acceptance": job["acceptance"]})


def cancel_job(store: JobStore, *, job_id: str, reason: str = "", keep_worktree: bool = False) -> dict[str, Any]:
    marker = store.cancel_marker_path(job_id)
    # Marker write + state save are atomic against the owning runner's final marker check.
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
    """Safely revert ONLY files touched by this job (or remove its isolated worktree) without harming unrelated WIP."""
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
