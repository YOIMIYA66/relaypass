"""Parallel multi-reviewer execution for independent read-only reviews."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import runner_cycle_review as _review
from . import runner_rereview as _rereview
from .adapters import get_adapter
from .core import DEFAULT_TIMEOUT_SECONDS, RelayError, parse_turn_response
from .policy import capture_snapshot, git_diff_excerpt
from .runner_common import (
    TERMINAL_STATES, PhaseEventCallback, _compact_payload, _emit_completed, _emit_gate_checked,
    _emit_review_completed, _emit_review_started, _finalize_cancel_if_requested, _mark_error,
    _progress, _recompute_credits, _record_partial_edits, _reject_cancelling,
    _reject_ungated_worker_error, _reload_under_slot, _save_round_artifacts, _save_round_job,
    _sync_worktree_patch, attach_events_log,
)
from .runner_cycle_review import (
    _call_reviewer, _latest_worker_response, _plan_review, _review_gate, _resolve_reviewer,
)
from .store import JobStore

_OPTIONAL_FIELDS = ("model", "effort", "binary", "label")
_BULLET_RE = re.compile(r"^[-*+]\s+")


def normalize_reviewers(reviewers: Sequence[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if reviewers is None or len(reviewers) == 0:
        raise RelayError("invalid_args", "reviewers must be a non-empty list when provided")
    entries: list[dict[str, Any]] = []
    for idx, raw in enumerate(reviewers):
        if not isinstance(raw, Mapping):
            raise RelayError("invalid_args", f"reviewers[{idx}] must be a mapping")
        backend = raw.get("backend")
        if not isinstance(backend, str) or not backend.strip():
            raise RelayError("invalid_args", f"reviewers[{idx}].backend must be a non-empty string")
        entry: dict[str, Any] = {"backend": backend.strip()}
        for field in _OPTIONAL_FIELDS:
            value = raw.get(field)
            if value is not None and not isinstance(value, str):
                raise RelayError("invalid_args", f"reviewers[{idx}].{field} must be a string or null")
            entry[field] = value.strip() if isinstance(value, str) and value.strip() else None
        entries.append(entry)
    return entries


def _outcome_field(outcome: Any, key: str, default: Any = None) -> Any:
    return outcome.get(key, default) if isinstance(outcome, Mapping) else getattr(outcome, key, default)


def merge_blocking_findings(outcomes: Sequence[Any]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for outcome in outcomes:
        text = _outcome_field(outcome, "response_text") or _outcome_field(outcome, "response") or ""
        status = _outcome_field(outcome, "status")
        parsed = _outcome_field(outcome, "parsed")
        if not status:
            status = parsed.get("status") if isinstance(parsed, Mapping) else getattr(parsed, "status", None)
            if not status:
                status = parse_turn_response(str(text), role="reviewer").status
        if status != "FAIL":
            continue
        label = _outcome_field(outcome, "label") or (
            f"{_outcome_field(outcome, 'backend') or ''}/{_outcome_field(outcome, 'model') or ''}"
        )
        for finding in _rereview.extract_blocking_findings(str(text)):
            cleaned = " ".join(_BULLET_RE.sub("", finding.strip()).split())
            key = cleaned.casefold()
            if key and key not in seen:
                seen.add(key)
                merged.append(f"[{label}] {cleaned}")
    return merged


def _reject_unreviewable(job: dict[str, Any]) -> None:
    if job["state"] == "gate_failed":
        raise RelayError("job_gate_failed", f"Job {job['job_id']!r} failed mechanical safety gates; fix via `reply` or clean up with `revert` before reviewing")
    _reject_ungated_worker_error(job)


def _build_specs(
    store: JobStore, job: dict[str, Any], entries: list[dict[str, Any]], *, allow_opaque: bool,
    worker_report: str, touched: list[str], effective_verify: list[str], diff_excerpt: str,
    deny_list: list[str], fix_diff_excerpt: str | None, round_base: int,
) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    job_id = job["job_id"]
    for offset, entry in enumerate(entries):
        backend = entry["backend"]
        adapter, model, effort, binary = _resolve_reviewer(job, backend, entry["model"], entry["effort"], allow_opaque, entry["binary"])
        round_index = round_base + offset
        plan = _plan_review(
            job, adapter, resolved_model=model, resolved_effort=effort, resume_reviewer=False,
            fix_diff_excerpt=fix_diff_excerpt, worker_report=worker_report, touched=touched,
            effective_verify=effective_verify, diff_excerpt=diff_excerpt, deny_list=deny_list,
            round_index=round_index,
        )
        specs.append({
            "label": entry["label"] or f"{backend}/{model}", "adapter": adapter, "model": model,
            "effort": effort, "binary": binary, "round_index": round_index,
            "round_dir": store.round_dir(job_id, round_index), "plan": plan,
        })
    return specs


def _call_all(
    pool: ThreadPoolExecutor, specs: list[dict[str, Any]], store: JobStore, job: dict[str, Any],
    exec_cwd: Path, timeout: int,
) -> list[Any]:
    futures = [
        pool.submit(
            _call_reviewer, store, job, spec["adapter"], prompt=spec["plan"].prompt, exec_cwd=exec_cwd,
            role="reviewer", model=spec["model"], effort=spec["effort"], resume_session_id=None,
            round_dir=spec["round_dir"], timeout=timeout, binary=spec["binary"],
        )
        for spec in specs
    ]
    results: list[Any] = []
    first_error: BaseException | None = None
    for future in futures:
        try:
            results.append(future.result())
        except BaseException as exc:
            first_error = first_error or exc
    if first_error is not None:
        raise first_error
    return results


def _persist_outcomes(
    job: dict[str, Any], specs: list[dict[str, Any]], results: list[Any], gate: Any,
    on_event: PhaseEventCallback | None,
) -> list[dict[str, Any]]:
    job_id = job["job_id"]
    outcomes: list[dict[str, Any]] = []
    for spec, result in zip(specs, results):
        round_index = spec["round_index"]
        _emit_gate_checked(on_event, job_id, round_index, "reviewer", gate)
        parsed = parse_turn_response(result.response_text, role="reviewer")
        record = _save_round_artifacts(
            spec["round_dir"], prompt=spec["plan"].prompt, result=result, parsed=parsed.to_dict(),
            gate=gate.to_dict(), kind="review", round_index=round_index,
        )
        job["rounds"].append(record)
        outcomes.append({
            "label": spec["label"], "round_index": round_index, "backend": result.backend,
            "model": result.model, "effort": result.effort, "status": parsed.status,
            "response_text": result.response_text, "parsed": parsed, "result": result, "record": record,
        })
    job["credits_summary"] = _recompute_credits(job["rounds"])
    return outcomes


def _write_multi_report(round_dir: Path, outcomes: list[dict[str, Any]]) -> str:
    sections = [
        f"## Reviewer {o['label']} (round {o['round_index']})\n\nVerdict: {o['parsed'].status}\n\n{o['response_text'].strip()}"
        for o in outcomes
    ]
    path = round_dir / "multi_review_report.md"
    path.write_text("\n\n".join(sections).rstrip() + "\n", encoding="utf-8", newline="\n")
    return str(path)


def _aggregate_state(gate_passed: bool, statuses: Sequence[str]) -> tuple[str, str]:
    if not gate_passed:
        return "gate_failed", "FAIL"
    for status, state in (("FAIL", "review_failed"), ("BLOCKED", "blocked"), ("NEED_INPUT", "need_input")):
        if status in statuses:
            return state, status
    if all(status == "PASS" for status in statuses):
        return "ready_for_final_review", "PASS"
    return "review_failed", "FAIL"


def _summary_entry(outcome: dict[str, Any]) -> dict[str, Any]:
    result, parsed = outcome["result"], outcome["parsed"]
    return {
        "label": outcome["label"], "round_index": outcome["round_index"], "backend": result.backend,
        "model": result.model, "effort": result.effort, "verdict": parsed.status,
        "inferred": parsed.inferred, "summary": parsed.summary,
        "report_path": outcome["record"]["response_path"], "credits": result.credits,
    }


def _run_multi_round(
    store: JobStore, job: dict[str, Any], entries: list[dict[str, Any]], *, effective_verify: list[str],
    allow_opaque: bool, quiet: bool, timeout: int, fix_diff_excerpt: str | None, exec_cwd: Path,
    on_event: PhaseEventCallback | None,
) -> dict[str, Any]:
    job_id = job["job_id"]
    audit_list = list(job.get("audit_logs") or [])
    deny_list = list(job.get("deny_globs") or [])
    peer_before = store.peer_worker_allow_globs(job_id, cwd=exec_cwd)
    before = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
    touched = list(job.get("touched_files") or [])
    initial_head = (job.get("initial_snapshot") or {}).get("head")
    base_head = initial_head if not job.get("forbid_commit", True) else None
    diff_excerpt = git_diff_excerpt(exec_cwd, touched, base_head=base_head)
    round_base = len(job.get("rounds") or []) + 1
    specs = _build_specs(
        store, job, entries, allow_opaque=allow_opaque, worker_report=_latest_worker_response(job),
        touched=touched, effective_verify=effective_verify, diff_excerpt=diff_excerpt,
        deny_list=deny_list, fix_diff_excerpt=fix_diff_excerpt, round_base=round_base,
    )
    _progress(quiet, f"multi-review round {round_base} ({len(specs)} reviewers) starting...")
    try:
        for spec in specs:
            _emit_review_started(on_event, job_id, spec["round_index"], spec["adapter"], spec["model"], resuming=False)
        with ThreadPoolExecutor(max_workers=min(len(specs), max(1, store.max_concurrent))) as pool:
            results = _call_all(pool, specs, store, job, exec_cwd, timeout)
        after = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
        peer_after = store.peer_worker_allow_globs(job_id, cwd=exec_cwd)
        gate = _review_gate(store, job, exec_cwd, before, after, sorted(set(peer_before) | set(peer_after)))
        outcomes = _persist_outcomes(job, specs, results, gate, on_event)
        merged_blocking = merge_blocking_findings(outcomes)
        report_path = _write_multi_report(specs[-1]["round_dir"], outcomes)
        state, verdict = _aggregate_state(gate.passed, [o["parsed"].status for o in outcomes])
        credits_values = [float(o["result"].credits) for o in outcomes
                          if isinstance(o["result"].credits, (int, float)) and not isinstance(o["result"].credits, bool)]
        first, last = outcomes[0], outcomes[-1]
        job["last_review"] = {
            "round_index": last["round_index"], "backend": first["result"].backend,
            "model": first["result"].model, "effort": first["result"].effort,
            "verdict": verdict, "inferred": any(o["parsed"].inferred for o in outcomes),
            "summary": " | ".join(
                f"[{o['label']}] {o['parsed'].status}: {o['parsed'].summary}".rstrip(": ") for o in outcomes
            ),
            "question": " ".join(q for q in (o["parsed"].question for o in outcomes) if q),
            "reason": " ".join(r for r in (o["parsed"].reason for o in outcomes) if r),
            "gate_passed": gate.passed, "gate_violations": list(gate.violations), "report_path": report_path,
            "credits": round(sum(credits_values), 6) if credits_values else None,
            "resumed": False, "clarified": False, "multi": True,
            "blocking_findings": merged_blocking, "reviews": [_summary_entry(o) for o in outcomes],
        }
        job["state"] = state
        job["last_error"] = None
        job["last_error_phase"] = None
        _save_round_job(store, job)
        for outcome in outcomes:
            _emit_review_completed(on_event, job_id, outcome["round_index"], outcome["result"], outcome["parsed"], gate)
    except BaseException as exc:
        finalized = _finalize_cancel_if_requested(store, job_id)
        if finalized is not None:
            return finalized
        _record_partial_edits(store, job, exec_cwd=exec_cwd, before=before, audit_list=audit_list)
        _mark_error(store, job, exc, phase="reviewer", update_session=False)
        raise
    _progress(quiet, f"multi-review round {round_base} done -> verdict={verdict}, gate={'PASS' if gate.passed else 'FAIL'}")
    payload = _finalize_cancel_if_requested(store, job_id) or _compact_payload(job)
    _emit_completed(on_event, job_id, "review", payload)
    return payload


def review_job_multi(
    store: JobStore, job_id: str, reviewers: Sequence[dict[str, Any]], verify_cmds: list[str] | None = None,
    allow_opaque: bool = False, quiet: bool = False, timeout: int = DEFAULT_TIMEOUT_SECONDS,
    fix_diff_excerpt: str | None = None, on_event: PhaseEventCallback | None = None,
) -> dict[str, Any]:
    entries = normalize_reviewers(reviewers)
    _review.get_adapter, _review.capture_snapshot = get_adapter, capture_snapshot
    _review._compact_payload, _review._save_round_job, _review._sync_worktree_patch = _compact_payload, _save_round_job, _sync_worktree_patch
    job = store.load_job(job_id)
    _reject_cancelling(job)
    if job["state"] in TERMINAL_STATES:
        raise RelayError("job_terminal", f"Job {job_id!r} is already {job['state']!r}")
    _reject_unreviewable(job)
    effective_verify = list(verify_cmds) if verify_cmds is not None else list(job.get("verify_cmds") or [])
    exec_cwd = Path(job["cwd"]).resolve()
    store.acquire_slot(job_id, cwd=exec_cwd, role="reviewer", allow_globs=[])
    try:
        job = _reload_under_slot(store, job_id)
        _reject_unreviewable(job)
        tracked = attach_events_log(store.job_dir(job_id) / "events.jsonl", on_event)
        return _run_multi_round(
            store, job, entries, effective_verify=effective_verify, allow_opaque=allow_opaque,
            quiet=quiet, timeout=timeout, fix_diff_excerpt=fix_diff_excerpt, exec_cwd=exec_cwd, on_event=tracked,
        )
    finally:
        store.release_slot(job_id, pid=os.getpid())
        _finalize_cancel_if_requested(store, job_id)
