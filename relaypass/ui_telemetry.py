"""Read-only workbench views over persisted jobs, collaboration records and stats."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from typing import Any

from .core import RelayError, extract_blocking_findings
from .hub_store import HubStore
from .stats import REWORK_KINDS, collect_stats
from .store import JobStore
from .ui_api import _int_range, _load_job, _records, _safe_text, _string_list

_BACKEND = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_ROUNDS = 120
_REVIEWS = 40
_THREADS = 12
_DECISIONS = 12
_ROWS = 100
_STAGE_BYTES = 384_000
_WORK = (*REWORK_KINDS, "fix")
_REVIEW = ("review", "reviewer", "rereview", "re-review")
_SUMMARY = (
    "total_jobs", "total_rounds", "first_pass_rate", "gate_pass_rate", "rework_rate",
    "avg_duration_ms", "median_duration_ms", "total_credits", "total_cost_usd",
)
_METRICS = ("jobs", "rounds", "gate_pass_rate", "avg_duration_ms", "total_credits", "total_cost_usd")


class _Bounds:
    """Report partial projections rather than presenting the visible slice as the whole record."""

    def __init__(self) -> None:
        self.truncated = False

    def text(self, value: Any, cap: int = 512) -> str:
        if not isinstance(value, str):
            return ""
        if len(value) > cap or len(value.encode("utf-8", "replace")) > cap:
            self.truncated = True
        # Redact before taking a prefix, including when the token crosses the display boundary.
        return _safe_text(value, cap)

    def strings(self, value: Any, limit: int = 12, cap: int = 512) -> list[str]:
        if not isinstance(value, list):
            return []
        if len(value) > limit:
            self.truncated = True
        items = (self.text(item, cap).strip() for item in _string_list(value[:limit]))
        return list(dict.fromkeys(item for item in items if item))

    def rows(self, rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        if len(rows) > limit:
            self.truncated = True
        return rows[:limit]


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and 0 <= value < 2**53:
        return value
    if isinstance(value, float) and math.isfinite(value) and value >= 0:
        return value
    return None


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _ordering(stage: dict[str, Any]) -> float:
    # Timestamps may include UTC offsets. Keep undated evidence in stable input order at the end.
    try:
        stamp = datetime.fromisoformat(stage["timestamp"])
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.timestamp()
    except (OSError, ValueError, OverflowError):
        return math.inf


def _findings(record: dict[str, Any], bounds: _Bounds) -> tuple[list[str], list[str]]:
    findings = bounds.strings(record.get("findings"))
    explicit = bounds.strings(record.get("blocking_findings"))
    blocking = list(dict.fromkeys(explicit + extract_blocking_findings(findings)))
    other = bounds.strings(record.get("advisory_findings"))
    advisory = [text for text in dict.fromkeys(other + findings) if text not in blocking]
    return blocking, advisory


def _verify_text(verify: dict[str, Any], bounds: _Bounds) -> str:
    # Summarize evidence, never the command, its captured output, or its report path.
    count = _number(verify.get("commands_count"))
    if count is None:
        return bounds.text(verify.get("summary"))
    failed = verify.get("failed_commands")
    suffix = f", {len(failed)} failed" if isinstance(failed, list) else ""
    return f"{count} command(s){suffix}"


def _stage(
    row: dict[str, Any], kind: str, bounds: _Bounds, index: int | None = None,
    review_group: int | None = None,
) -> dict[str, Any]:
    gate = _mapping(row.get("gate"))
    parsed = _mapping(row.get("parsed"))
    verify = row if kind == "verify" else _mapping(row.get("verify") or row.get("verification"))
    verified = _flag(verify.get("passed", row.get("verify_passed")))
    gated = _flag(gate.get("passed", row.get("gate_passed")))
    violations = gate.get("violations") or gate.get("gate_violations") or row.get("gate_violations")
    status = bounds.text(row.get("verdict") or parsed.get("status") or row.get("status"), 64).upper()
    if gated is False:
        status = "GATE_FAILED"
    elif verified is False:
        status = "VERIFY_FAILED"
    elif not status and gated is True:
        status = "GATE_PASSED"
    elif not status and verified is True:
        status = "PASS" if kind == "verify" else "VERIFY_PASSED"
    stamp = row.get("timestamp") or row.get("resolved_at") or row.get("reviewed_at") or row.get("created_at")
    resumed = row.get("resumed_session") is True or row.get("resumed") is True
    warm = row.get("warm_rereview") is True or (kind == "rereview" and resumed)
    summary = row.get("summary") or parsed.get("summary")
    if kind == "decision":
        summary = row.get("decision") or row.get("question")
    blocking, advisory = _findings({**parsed, **row}, bounds)
    return {
        "round": index, "kind": kind, "review_group": review_group, "timestamp": bounds.text(stamp, 64),
        "backend": bounds.text(row.get("backend"), 128), "model": bounds.text(row.get("model"), 160),
        "duration_ms": _number(row.get("duration_ms")), "status": status or "UNKNOWN",
        "resumed_session": resumed or warm, "warm_rereview": warm,
        "gate_passed": gated, "gate_violations": bounds.strings(violations),
        "verify_passed": verified, "verification": _verify_text(verify, bounds),
        "blocking": blocking, "advisory": advisory, "summary": bounds.text(summary, 1024),
    }


def _round_stages(
    job: dict[str, Any], rounds: list[dict[str, Any]], bounds: _Bounds,
) -> tuple[list[dict[str, Any]], int]:
    stages: list[dict[str, Any]] = []
    previous = _mapping(job.get("last_review"))
    workers = reviews = rework = 0
    wave_id = 0
    saw_fix_since_review = False
    start = max(0, len(rounds) - _ROUNDS)
    if start:
        bounds.truncated = True
    for position, row in enumerate(rounds, 1):
        role = row.get("kind") or row.get("role")
        index = row.get("round_index")
        if type(index) is not int or not 1 <= index < 2**53:
            index = position
        group: int | None = None
        if role in _WORK:
            is_fix = workers > 0 or role == "fix"
            rework += int(is_fix)
            workers += 1
            wave_id += 1
            saw_fix_since_review = is_fix
            kind = "fix" if is_fix else "worker"
        elif role in _REVIEW:
            # The runner records resume on last_review, not on every persisted round.
            if previous.get("source") != "external" and previous.get("round_index") == index:
                row = {**previous, **row}
            warm = any(row.get(key) is True for key in ("resumed", "warm_rereview", "resumed_session"))
            rereview = warm or role in ("rereview", "re-review") or (reviews > 0 and saw_fix_since_review)
            kind = "rereview" if rereview else "reviewer"
            reviews += 1
            saw_fix_since_review = False
            group = wave_id or 1
        elif role == "review_clarify":
            kind = "reviewer"  # Trailer clarification is not another fix/re-review cycle.
            group = wave_id or 1
        elif role == "verify":
            kind = "verify"
        else:
            kind = "unknown"
        if position > start:
            stages.append(_stage(row, kind, bounds, index, group))
    latest = _mapping(job.get("last_verify"))
    if latest and not any(stage["verify_passed"] is not None for stage in stages):
        # Only a job-level snapshot may exist; do not attribute it to a guessed worker.
        stages.append(_stage(latest, "verify", bounds))
    return stages, rework


def _collaboration(
    hub: HubStore, job_id: str, bounds: _Bounds,
) -> tuple[list[dict[str, Any]], list[str], int]:
    stages: list[dict[str, Any]] = []
    pins: dict[str, None] = {}
    threads = bounds.rows(hub.list_threads(job_id=job_id, limit=_THREADS + 1), _THREADS)
    for thread in reversed(threads):
        pins.update(dict.fromkeys(bounds.strings(thread.get("must_preserve"), 40)))
        rows = hub.list_decisions(thread_id=thread["thread_id"], limit=_DECISIONS + 1)
        for decision in reversed(bounds.rows(rows, _DECISIONS)):
            if decision.get("job_id") not in (None, job_id):
                continue
            stages.append(_stage(decision, "decision", bounds))
            pins.update(dict.fromkeys(bounds.strings(decision.get("must_preserve"), 40)))
    # Hub is authoritative. job.external_reviews is a mirror, not an additional set of events.
    reviews = bounds.rows(hub.list_external_reviews(job_id=job_id, limit=_REVIEWS + 1), _REVIEWS)
    for review in reversed(reviews):
        stages.append(_stage(review, "external_review", bounds))
        pins.update(dict.fromkeys(bounds.strings(review.get("must_preserve"), 40)))
    if len(pins) > 40:
        bounds.truncated = True
    return stages, list(pins)[:40], len(reviews)


def _first_pass(stages: list[dict[str, Any]], state: str, rework: int, partial: bool) -> bool | None:
    failures = {"GATE_FAILED", "VERIFY_FAILED", "FAIL", "CHANGES_REQUESTED", "BLOCKED"}
    if rework or any(stage["status"] in failures for stage in stages):
        return False
    if state in ("gate_failed", "verify_failed", "review_failed", "changes_requested"):
        return False
    if partial or state not in ("ready_for_final_review", "completed", "accepted"):
        return None
    if not any(stage["kind"] == "worker" and stage["gate_passed"] is True for stage in stages):
        return None
    if state == "completed" or any(
        stage["kind"] in ("reviewer", "rereview", "external_review") and stage["status"] == "PASS"
        for stage in stages
    ):
        return True
    return None


def _bounded_timeline(stages: list[dict[str, Any]], bounds: _Bounds) -> list[dict[str, Any]]:
    stages.sort(key=_ordering)
    budget = _STAGE_BYTES
    latest: list[dict[str, Any]] = []
    for stage in reversed(stages):
        budget -= len(json.dumps(stage, ensure_ascii=True, separators=(",", ":"))) + 1
        if budget < 0 or len(latest) >= _ROUNDS:
            bounds.truncated = True
            break
        latest.append(stage)
    return latest[::-1]


def build_job_lineage(store: JobStore, hub: HubStore, job_id: str) -> dict[str, Any]:
    """Project only known fields. Never open a transcript, report or path from a job."""
    job = _load_job(store, job_id)
    bounds = _Bounds()
    rounds = _records(job.get("rounds"))
    stages, rework = _round_stages(job, rounds, bounds)
    events, pins, review_count = _collaboration(hub, job_id, bounds)
    stages.extend(events)
    state = bounds.text(job.get("state"), 80)
    first_pass = _first_pass(stages, state, rework, bounds.truncated)
    timeline = _bounded_timeline(stages, bounds)
    return {
        "job_id": bounds.text(job_id, 64),
        "summary": {
            "total_rounds": len(rounds), "rework_rounds": rework, "first_pass": first_pass,
            "final_state": state, "external_reviews_count": review_count,
        },
        "must_preserve": pins, "timeline": timeline, "truncated": bounds.truncated,
    }


def _gate_rejections(data: dict[str, Any], bounds: _Bounds) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for entry in bounds.rows(_records(data.get("top_gate_violations")), 10):
        count = _number(entry.get("count"))
        if not isinstance(count, int) or count == 0:
            continue
        rows.append({"category": bounds.text(entry.get("violation"), 240), "count": count})
    # collect_stats exposes only the top buckets, not the global number of violations.
    total = sum(row["count"] for row in rows)
    for row in rows:
        row["percentage"] = round(100 * row["count"] / total, 2)
    return rows


def _states(summary: dict[str, Any], bounds: _Bounds) -> dict[str, int]:
    result: dict[str, int] = {}
    for index, (name, value) in enumerate(_mapping(summary.get("jobs_by_state")).items()):
        if index >= _ROWS:
            bounds.truncated = True
            break
        count = _number(value)
        if isinstance(count, int):
            label = bounds.text(name, 80) or "unknown"
            result[label] = result.get(label, 0) + count
    return result


def _backends(data: dict[str, Any], bounds: _Bounds) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for row in bounds.rows(_records(data.get("by_backend")), _ROWS):
        result.append({
            "backend": bounds.text(row.get("backend"), 64),
            **{key: _number(row.get(key)) for key in _METRICS},
            "models": bounds.strings(row.get("models"), 20, 128),
        })
    return result


def build_ui_telemetry(
    store: JobStore, *, days: int | None = 30, backend: str | None = None,
) -> dict[str, Any]:
    """Adapt collect_stats, preserving absent measurements and excluding paths and samples."""
    if days is not None:
        _int_range("days", days, 1, 3650)
    if backend is not None and (not isinstance(backend, str) or not _BACKEND.fullmatch(backend)):
        raise RelayError("invalid_args", "backend must be a safe identifier of 1 to 64 characters.")
    data = collect_stats(store, days=float(days) if days is not None else None, backend=backend)
    bounds = _Bounds()
    summary = _mapping(data.get("summary"))
    # No rework does not imply success. Leave first_pass_rate null unless stats records it.
    return {
        "window_days": days, "generated_at": bounds.text(data.get("generated_at"), 64),
        "summary": {
            **{key: _number(summary.get(key)) for key in _SUMMARY},
            "states": _states(summary, bounds),
        },
        "gate_rejections": _gate_rejections(data, bounds),
        "backends": _backends(data, bounds),
        "truncated": bounds.truncated,
    }
