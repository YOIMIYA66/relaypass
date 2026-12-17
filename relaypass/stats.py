"""Vendor-neutral local execution telemetry over persisted job and flow records."""

from __future__ import annotations

import json
import math
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .core import RelayError, utc_now
from .stats_format import (
    CSV_COLUMNS as CSV_COLUMNS,
    FORMATS as FORMATS,
    format_stats_output as format_stats_output,
    render_stats_csv as render_stats_csv,
    render_stats_markdown as render_stats_markdown,
)
from .store import JobStore
from .validate import _is_link_or_junction

SECONDS_PER_DAY = 86400.0
GATE_FAILED_STATE = "gate_failed"
REWORK_KINDS = ("worker", "readonly", "start", "reply")
UNKNOWN_STATE = "unknown"
MAX_TOP_VIOLATIONS = 10
MAX_SAMPLE_CHARS = 200
_VIOLATION_PREFIXES = (
    "Modified path outside --allow whitelist:",
    "Modified forbidden path:",
    "Unauthorized git commit/HEAD change:",
    "Protected audit log changed during run:",
    "Git index assume-unchanged/skip-worktree flags changed during run:",
)
_READ_ONLY_VIOLATION = "Read-only role modified workspace files"


@dataclass
class _Usage:
    total: float = 0.0
    seen: bool = False

    def add(self, value: float | None) -> None:
        if value is not None:
            self.total += value
            self.seen = True

    def merge(self, other: _Usage) -> None:
        if other.seen:
            self.total += other.total
            self.seen = True

    def value(self) -> float | None:
        return round(self.total, 6) if self.seen else None


@dataclass
class _BackendTotals:
    jobs: int = 0
    rounds: int = 0
    gate_checked_rounds: int = 0
    gate_passed_rounds: int = 0
    durations: list[float] = field(default_factory=list)
    credits: _Usage = field(default_factory=_Usage)
    cost_usd: _Usage = field(default_factory=_Usage)
    models: set[str] = field(default_factory=set)


@dataclass
class _Accumulator:
    total_rounds: int = 0
    gate_checked_rounds: int = 0
    gate_passed_rounds: int = 0
    gate_checked_jobs: int = 0
    gate_passed_jobs: int = 0
    reworked_jobs: int = 0
    first_pass_jobs: int = 0
    first_pass_eligible: int = 0
    job_durations: list[float] = field(default_factory=list)
    states: dict[str, int] = field(default_factory=dict)
    credits: _Usage = field(default_factory=_Usage)
    cost_usd: _Usage = field(default_factory=_Usage)
    backends: dict[str, _BackendTotals] = field(default_factory=dict)
    violations: dict[str, dict[str, Any]] = field(default_factory=dict)

    def backend(self, name: Any) -> _BackendTotals | None:
        if not isinstance(name, str) or not name:
            return None
        return self.backends.setdefault(name, _BackendTotals())

    def add_violation(self, raw: Any) -> None:
        bucket = _normalize_violation(raw)
        if not bucket:
            return
        entry = self.violations.setdefault(
            bucket, {"violation": bucket, "count": 0, "sample": raw.strip()[:MAX_SAMPLE_CHARS]}
        )
        entry["count"] += 1


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _rate(numerator: int, denominator: int) -> float | None:
    return None if denominator == 0 else round(numerator / denominator, 4)


def _duration_stats(samples: list[float]) -> tuple[float | None, float | None, float | None]:
    if not samples:
        return None, None, None
    ordered = sorted(samples)
    rank = (len(ordered) - 1) * 0.95
    lower = math.floor(rank)
    upper = min(lower + 1, len(ordered) - 1)
    p95 = ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower)
    return round(statistics.fmean(ordered), 2), round(statistics.median(ordered), 2), round(p95, 2)


def _total_ms(samples: list[float]) -> int | None:
    return int(round(sum(samples))) if samples else None


def _normalize_violation(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    text = " ".join(raw.split())
    if not text:
        return ""
    for prefix in _VIOLATION_PREFIXES:
        if text.startswith(prefix):
            return prefix[:-1]
    if text.startswith("Read-only role ") and "modified workspace files:" in text:
        return _READ_ONLY_VIOLATION
    return text


def _validate_filters(days: float | None, backend: str | None) -> tuple[float | None, str | None]:
    if days is not None:
        if isinstance(days, bool) or not isinstance(days, (int, float)) or not math.isfinite(days) or days <= 0:
            raise RelayError("invalid_args", f"days must be a finite number greater than 0 (got {days!r})")
        days = float(days)
    if backend is not None:
        backend = backend.strip() if isinstance(backend, str) else ""
        if not backend:
            raise RelayError("invalid_args", "backend filter must be a non-empty string")
    return days, backend


def _record_timestamp(record: dict[str, Any], path: Path) -> float:
    for key in ("updated_at", "created_at"):
        raw = record.get(key)
        if not isinstance(raw, str):
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _scan_dir(base: Path, filename: str) -> tuple[list[tuple[Path, dict[str, Any]]], int]:
    """Read `<entry>/<filename>` objects below `base`, skipping anything linked, escaping, or corrupt."""
    records: list[tuple[Path, dict[str, Any]]] = []
    skipped = 0
    if _is_link_or_junction(base):  # checked before exists() so dangling links are still refused
        return records, skipped + 1
    if not base.exists():
        return records, skipped
    if not base.is_dir():
        return records, skipped + 1
    try:
        entries = sorted(base.iterdir(), key=lambda path: path.name)
    except OSError:
        return records, skipped
    for entry in entries:
        path = entry / filename
        try:
            linked = _is_link_or_junction(entry) or _is_link_or_junction(path)
            is_dir = entry.is_dir()
        except OSError:
            skipped += 1
            continue
        if linked:
            skipped += 1
            continue
        if not is_dir:
            continue
        try:
            resolved = entry.resolve(strict=True)
            if resolved.parent != base.resolve() or path.resolve(strict=True).parent != resolved:
                raise OSError(f"entry escapes {base}")
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            skipped += 1
            continue
        if not isinstance(raw, dict):
            skipped += 1
            continue
        records.append((entry, raw))
    return records, skipped


def _rounds(record: dict[str, Any]) -> list[dict[str, Any]]:
    raw = record.get("rounds")
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


def _included_rounds(job: dict[str, Any], backend: str | None) -> list[dict[str, Any]]:
    rounds = _rounds(job)
    if backend is None:
        return rounds
    return [item for item in rounds if (item.get("backend") or job.get("backend")) == backend]


def _owner(job: dict[str, Any]) -> str:
    primary = _text(job.get("backend"))
    if primary:
        return primary
    for row in _rounds(job):
        if (row.get("kind") or row.get("role")) in (*REWORK_KINDS, "fix") and _text(row.get("backend")):
            return _text(row["backend"])
    return ""


def _first_pass(job: dict[str, Any], state: str, reworked: bool) -> bool | None:
    # Inspect all evidence, including reviews by other backends excluded from spend.
    rounds = _rounds(job)
    if not rounds or state in ("running", "queued", "pending", "starting", "in_progress"):
        return None
    failures = ("gate_failed", "verify_failed", "review_failed", "changes_requested", "fail", "failed", "rejected")
    if state in failures or _as_dict(job.get("last_verify")).get("passed") is False:
        return False
    passed = False
    external = job.get("external_reviews")
    reviews = [_as_dict(job.get("last_review"))]
    if isinstance(external, list):
        reviews.extend(_as_dict(row) for row in external)
    for row in rounds + reviews:
        kind = row.get("kind") or row.get("role")
        gate = _as_dict(row.get("gate")).get("passed", row.get("gate_passed"))
        verify = row if kind == "verify" else _as_dict(row.get("verify") or row.get("verification"))
        verdict = _text(row.get("verdict") or _as_dict(row.get("parsed")).get("status") or row.get("status")).lower()
        if gate is False or verify.get("passed", row.get("verify_passed")) is False or verdict in failures:
            return False
        review = kind in ("review", "reviewer", "rereview", "re-review", "review_clarify") or "verdict" in row
        if review and verdict == "blocked":
            return False
        passed |= gate is True or (review and verdict in ("pass", "passed", "approved"))
    if passed and state in ("ready_for_final_review", "completed", "accepted", "passed", "pass", "done"):
        return not reworked
    return None


def _first_num(*candidates: Any) -> float | None:
    return next((number for candidate in candidates if (number := _num(candidate)) is not None), None)


def _round_usage(record: dict[str, Any]) -> tuple[float | None, float | None]:
    usage, parsed = _as_dict(record.get("usage")), _as_dict(record.get("parsed"))
    credits = _first_num(record.get("credits"), usage.get("credits"), parsed.get("credits"))
    cost = _first_num(record.get("cost_usd"), usage.get("cost_usd"), parsed.get("cost_usd"))
    return credits, cost


def _violations(gate: dict[str, Any]) -> list[Any]:
    raw = gate.get("violations") or gate.get("gate_violations")
    return raw if isinstance(raw, list) else []


def _fallback_usage(job: dict[str, Any], backend: str | None, credits: _Usage, cost: _Usage, acc: _Accumulator) -> None:
    if credits.seen or cost.seen:
        return
    summary = _as_dict(job.get("credits_summary"))
    total_credits, total_cost = _num(summary.get("total_credits")), _num(summary.get("total_cost_usd"))
    owner = _owner(job)
    if total_credits is None and total_cost is None:
        return
    if backend is not None and owner != backend:
        return
    credits.add(total_credits)
    cost.add(total_cost)
    entry = acc.backend(owner)
    if entry is not None:
        entry.credits.add(total_credits)
        entry.cost_usd.add(total_cost)


def _aggregate_job(job: dict[str, Any], rounds: list[dict[str, Any]], backend: str | None, acc: _Accumulator) -> None:
    checked = failed = 0
    duration = 0.0
    timed = False
    round_credits, round_cost = _Usage(), _Usage()
    for record in rounds:
        entry = acc.backend(record.get("backend") or job.get("backend"))
        gate = _as_dict(record.get("gate"))
        passed = gate.get("passed")
        checked_here = isinstance(passed, bool)
        number = _num(record.get("duration_ms"))
        credits, cost = _round_usage(record)
        acc.total_rounds += 1
        round_credits.add(credits)
        round_cost.add(cost)
        if number is not None and number >= 0:
            timed = True
            duration += number
        if entry is not None:
            entry.rounds += 1
            entry.credits.add(credits)
            entry.cost_usd.add(cost)
            model = _text(record.get("model")).strip()
            if model:
                entry.models.add(model)
            if number is not None and number >= 0:
                entry.durations.append(number)
        if not checked_here:
            continue
        checked += 1
        failed = failed or passed is False
        acc.gate_checked_rounds += 1
        acc.gate_passed_rounds += int(passed is True)
        if entry is not None:
            entry.gate_checked_rounds += 1
            entry.gate_passed_rounds += int(passed is True)
        if passed is False:
            for item in _violations(gate):
                acc.add_violation(item)
    state = _text(job.get("state")) or UNKNOWN_STATE
    acc.states[state] = acc.states.get(state, 0) + 1
    gate_failed = state == GATE_FAILED_STATE
    if checked or gate_failed:
        acc.gate_checked_jobs += 1
        acc.gate_passed_jobs += int(not failed and not gate_failed)
    kinds = [row.get("kind") or row.get("role") for row in _rounds(job)]
    reworked = "fix" in kinds or sum(kind in REWORK_KINDS for kind in kinds) > 1
    acc.reworked_jobs += int(reworked)
    outcome = _first_pass(job, state, reworked)
    acc.first_pass_eligible += int(outcome is not None)
    acc.first_pass_jobs += int(outcome is True)
    if timed:
        acc.job_durations.append(duration)
    _fallback_usage(job, backend, round_credits, round_cost, acc)
    acc.credits.merge(round_credits)
    acc.cost_usd.merge(round_cost)
    entry = acc.backend(_owner(job))
    if entry is not None:
        entry.jobs += 1


def _flow_view(flow: dict[str, Any], backend: str | None) -> dict[str, Any] | None:
    raw = flow.get("trace")
    entries = raw if isinstance(raw, list) else []
    if backend is not None and not any(isinstance(item, dict) and item.get("backend") == backend for item in entries):
        return None
    return {
        "steps": len(entries),
        "all_passed": all(isinstance(item, dict) and item.get("gate_passed") is True for item in entries),
    }


@dataclass
class _FlowCounts:
    total: int = 0
    skipped: int = 0
    all_gates_passed: int = 0
    steps: int = 0


def _summary(acc: _Accumulator, jobs_skipped: int, flows: _FlowCounts) -> dict[str, Any]:
    avg, median, p95 = _duration_stats(acc.job_durations)
    total_jobs = sum(acc.states.values())
    return {
        "total_jobs": total_jobs,
        "total_flows": flows.total,
        "total_rounds": acc.total_rounds,
        "skipped_jobs": jobs_skipped,
        "skipped_flows": flows.skipped,
        "jobs_by_state": {key: acc.states[key] for key in sorted(acc.states)},
        "gate_checked_jobs": acc.gate_checked_jobs,
        "gate_passed_jobs": acc.gate_passed_jobs,
        "gate_pass_rate": _rate(acc.gate_passed_jobs, acc.gate_checked_jobs),
        "gate_checked_rounds": acc.gate_checked_rounds,
        "gate_passed_rounds": acc.gate_passed_rounds,
        "round_gate_pass_rate": _rate(acc.gate_passed_rounds, acc.gate_checked_rounds),
        "first_pass_jobs": acc.first_pass_jobs,
        "first_pass_eligible": acc.first_pass_eligible,
        "first_pass_rate": _rate(acc.first_pass_jobs, acc.first_pass_eligible),
        "reworked_jobs": acc.reworked_jobs,
        "rework_rate": _rate(acc.reworked_jobs, total_jobs),
        "total_duration_ms": _total_ms(acc.job_durations),
        "avg_duration_ms": avg,
        "median_duration_ms": median,
        "p95_duration_ms": p95,
        "total_credits": acc.credits.value(),
        "total_cost_usd": acc.cost_usd.value(),
        "flows_all_gates_passed": flows.all_gates_passed,
        "flows_total_steps": flows.steps,
    }


def _backend_rows(acc: _Accumulator) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name in sorted(acc.backends):
        item = acc.backends[name]
        avg, median, _p95 = _duration_stats(item.durations)
        rows.append(
            {
                "backend": name,
                "jobs": item.jobs,
                "rounds": item.rounds,
                "gate_checked_rounds": item.gate_checked_rounds,
                "gate_passed_rounds": item.gate_passed_rounds,
                "gate_pass_rate": _rate(item.gate_passed_rounds, item.gate_checked_rounds),
                "avg_duration_ms": avg,
                "median_duration_ms": median,
                "total_duration_ms": _total_ms(item.durations),
                "total_credits": item.credits.value(),
                "total_cost_usd": item.cost_usd.value(),
                "models": sorted(item.models),
            }
        )
    return rows


def collect_stats(
    store: JobStore,
    *,
    days: float | None = None,
    backend: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Summarize persisted job and flow records; unreadable or linked entries are skipped, never fatal."""
    days, backend = _validate_filters(days, backend)
    moment = time.time() if now is None else float(now)
    cutoff = None if days is None else moment - days * SECONDS_PER_DAY
    jobs, skipped_jobs = _scan_dir(store.jobs_dir, "job.json")
    flows, skipped_flows = _scan_dir(store.root / "flows", "flow.json")
    acc = _Accumulator()
    for path, job in jobs:
        if (backend is None or _owner(job) == backend) and (cutoff is None or _record_timestamp(job, path) >= cutoff):
            _aggregate_job(job, _included_rounds(job, backend), backend, acc)
    flows_count = _FlowCounts(skipped=skipped_flows)
    for path, flow in flows:
        view = _flow_view(flow, backend)
        if view is None or (cutoff is not None and _record_timestamp(flow, path) < cutoff):
            continue
        flows_count.total += 1
        flows_count.all_gates_passed += int(view["all_passed"])
        flows_count.steps += int(view["steps"])
    violations = sorted(acc.violations.values(), key=lambda item: (-item["count"], item["violation"]))
    return {
        "generated_at": utc_now(),
        "state_dir": str(store.root),
        "filters": {"days": float(days) if days is not None else None, "backend": backend},
        "summary": _summary(acc, skipped_jobs, flows_count),
        "by_backend": _backend_rows(acc),
        "top_gate_violations": violations[:MAX_TOP_VIOLATIONS],
    }
