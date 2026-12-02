"""Core orchestration engine: start, bidirectional reply, independent review, and automated cycle."""

from __future__ import annotations

import json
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
from .policy import WorkspaceSnapshot, capture_snapshot, evaluate_gate, git_diff_excerpt
from .store import JobStore

TERMINAL_STATES = frozenset({"accepted", "cancelled"})


def probe_backends(names: list[str] | None = None, *, binaries: dict[str, str] | None = None) -> dict[str, Any]:
    """Probe installed official CLI backends and report availability, versions, and models."""
    targets = names or list_backends(include_fake=False)
    bins = binaries or {}
    results: dict[str, Any] = {}
    for name in targets:
        adapter = get_adapter(name)
        results[name] = adapter.probe(binary=bins.get(name))
    return {"probed_at": utc_now(), "backends": results}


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
        if isinstance(c, (int, float)):
            has_credits = True
            total_credits += float(c)
            bucket["credits"] = round(bucket["credits"] + float(c), 6)
        u = r.get("cost_usd")
        if isinstance(u, (int, float)):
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
    backend: str = "qoder",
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
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    binary: str | None = None,
) -> dict[str, Any]:
    """Start a new delegated job (worker or readonly) with mechanical pre/post gates."""
    if role not in ("worker", "readonly"):
        raise RelayError("invalid_role", f"start_job supports role 'worker' or 'readonly', got {role!r}")
    resolved_cwd = cwd.resolve()
    if not resolved_cwd.is_dir():
        raise RelayError("invalid_cwd", f"Working directory does not exist: {resolved_cwd}")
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
    store.acquire_slot(jid, cwd=resolved_cwd, role=role, allow_globs=allow_list)
    try:
        before = capture_snapshot(resolved_cwd, audit_logs=audit_list)
        job: dict[str, Any] = {
            "job_id": jid,
            "created_at": utc_now(),
            "updated_at": utc_now(),
            "state": "running",
            "cwd": str(resolved_cwd),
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
            "brief": brief.strip(),
            "native_session_id": None,
            "initial_snapshot": before.to_dict(),
            "touched_files": [],
            "rounds": [],
            "credits_summary": {},
            "last_review": None,
            "last_error": None,
        }
        store.create_job(job)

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
        try:
            result = adapter.run_round(
                prompt=wrapped_prompt,
                cwd=resolved_cwd,
                role=role,
                model=resolved_model,
                effort=resolved_effort,
                resume_session_id=None,
                round_dir=rdir,
                timeout=timeout,
                binary=binary,
            )
        except RelayError as exc:
            job["state"] = "error"
            job["last_error"] = exc.to_dict()
            store.save_job(job)
            raise

        after = capture_snapshot(resolved_cwd, audit_logs=audit_list)
        gate = evaluate_gate(
            before,
            after,
            role=role,
            allow_globs=allow_list,
            deny_globs=deny_list,
            forbid_commit=forbid_commit,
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
        job["rounds"].append(rec)
        job["credits_summary"] = _recompute_credits(job["rounds"])
        job["state"] = _state_from_worker_round(role, gate.passed, parsed.status)
        job["last_error"] = None
        store.save_job(job)
        return _compact_payload(job)
    finally:
        store.release_slot(jid)


def reply_job(
    store: JobStore,
    *,
    job_id: str,
    message: str,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    binary: str | None = None,
) -> dict[str, Any]:
    """Continue an existing delegated job in its exact native session (bidirectional multi-turn)."""
    if not (message or "").strip():
        raise RelayError("empty_message", "Reply message cannot be empty")
    job = store.load_job(job_id)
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
    use_binary = binary or job.get("binary")

    store.acquire_slot(job_id, cwd=resolved_cwd, role=role, allow_globs=allow_list)
    try:
        before = capture_snapshot(resolved_cwd, audit_logs=audit_list)
        job["state"] = "running"
        store.save_job(job)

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
        try:
            result = adapter.run_round(
                prompt=wrapped_prompt,
                cwd=resolved_cwd,
                role=role,
                model=job["model"],
                effort=job.get("effort"),
                resume_session_id=sid,
                round_dir=rdir,
                timeout=timeout,
                binary=use_binary,
            )
        except RelayError as exc:
            job["state"] = "error"
            job["last_error"] = exc.to_dict()
            store.save_job(job)
            raise

        after = capture_snapshot(resolved_cwd, audit_logs=audit_list)
        gate = evaluate_gate(
            before,
            after,
            role=role,
            allow_globs=allow_list,
            deny_globs=deny_list,
            forbid_commit=forbid_commit,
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

        # Update cumulative worker-touched files (excluding unrelated external edits).
        init_files = (job.get("initial_snapshot") or {}).get("files") or {}
        candidates = set(job.get("touched_files") or []) | set(gate.touched_files)
        cumulative = sorted(f for f in candidates if init_files.get(f) != after.files.get(f))

        job["native_session_id"] = result.native_session_id or sid
        job["touched_files"] = cumulative
        job["rounds"].append(rec)
        job["credits_summary"] = _recompute_credits(job["rounds"])
        job["state"] = _state_from_worker_round(role, gate.passed, parsed.status)
        job["last_error"] = None
        store.save_job(job)
        return _compact_payload(job)
    finally:
        store.release_slot(job_id)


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
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    binary: str | None = None,
) -> dict[str, Any]:
    """Run a fresh, zero-context, read-only independent reviewer over a job's current diff."""
    job = store.load_job(job_id)
    if job["state"] in TERMINAL_STATES:
        raise RelayError("job_terminal", f"Job {job_id!r} is already {job['state']!r}")

    resolved_cwd = Path(job["cwd"]).resolve()
    rev_backend_name = reviewer_backend or job["backend"]
    adapter = get_adapter(rev_backend_name)
    resolved_model, resolved_effort = adapter.resolve_model(
        reviewer_model,
        reviewer_effort,
        role="reviewer",
        allow_opaque=allow_opaque or bool(job.get("allow_opaque")),
        binary=binary,
    )
    audit_list = list(job.get("audit_logs") or [])
    deny_list = list(job.get("deny_globs") or [])
    effective_verify = list(verify_cmds) if verify_cmds is not None else list(job.get("verify_cmds") or [])

    store.acquire_slot(job_id, cwd=resolved_cwd, role="reviewer", allow_globs=[])
    try:
        before = capture_snapshot(resolved_cwd, audit_logs=audit_list)
        touched = list(job.get("touched_files") or [])
        diff_excerpt = git_diff_excerpt(resolved_cwd, touched)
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

        try:
            result = adapter.run_round(
                prompt=review_prompt,
                cwd=resolved_cwd,
                role="reviewer",
                model=resolved_model,
                effort=resolved_effort,
                resume_session_id=None,  # Strictly zero-context fresh review!
                round_dir=rdir,
                timeout=timeout,
                binary=binary,
            )
        except RelayError as exc:
            job["state"] = "error"
            job["last_error"] = exc.to_dict()
            store.save_job(job)
            raise

        after = capture_snapshot(resolved_cwd, audit_logs=audit_list)
        gate = evaluate_gate(
            before,
            after,
            role="reviewer",
            forbid_commit=True,
        )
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
        store.save_job(job)
        return _compact_payload(job)
    finally:
        store.release_slot(job_id)


def run_cycle(
    store: JobStore,
    *,
    cwd: Path | None = None,
    brief: str | None = None,
    resume_job_id: str | None = None,
    reply_message: str | None = None,
    backend: str = "qoder",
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
    max_fix_rounds: int = 1,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    worker_binary: str | None = None,
    reviewer_binary: str | None = None,
) -> dict[str, Any]:
    """Automated Worker -> Mechanical Gate -> Independent Reviewer -> Auto-Fix -> Final Handoff loop.

    Can start a fresh job (`cwd` + `brief`) OR resume a paused job (`resume_job_id` + `reply_message`)
    after the coordinator answered a `NEED_INPUT` question, then proceed into independent review.
    """
    if resume_job_id:
        if not (reply_message or "").strip():
            raise RelayError("empty_message", "--resume-job requires --message/--message-file")
        step = reply_job(
            store,
            job_id=resume_job_id,
            message=reply_message,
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
            timeout=timeout,
            binary=worker_binary,
        )
        active_job_id = step["job_id"]

    if step["state"] != "awaiting_review":
        return step

    fix_attempts = 0
    max_fixes = max(0, int(max_fix_rounds))
    while True:
        rev = review_job(
            store,
            job_id=active_job_id,
            reviewer_backend=reviewer_backend,
            reviewer_model=reviewer_model,
            reviewer_effort=reviewer_effort,
            verify_cmds=verify_cmds,
            allow_opaque=allow_opaque,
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
            timeout=timeout,
            binary=worker_binary,
        )
        if step["state"] != "awaiting_review":
            return step


def accept_job(store: JobStore, *, job_id: str, note: str = "") -> dict[str, Any]:
    job = store.load_job(job_id)
    job["state"] = "accepted"
    job["acceptance"] = {"accepted_at": utc_now(), "note": note.strip()}
    store.save_job(job)
    return _compact_payload(job, extra={"acceptance": job["acceptance"]})


def cancel_job(store: JobStore, *, job_id: str, reason: str = "") -> dict[str, Any]:
    job = store.load_job(job_id)
    store.release_slot(job_id)
    job["state"] = "cancelled"
    job["cancellation"] = {"cancelled_at": utc_now(), "reason": reason.strip()}
    store.save_job(job)
    return _compact_payload(job, extra={"cancellation": job["cancellation"]})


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
