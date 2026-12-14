"""Vendor-neutral local execution telemetry over persisted job and flow records."""

from __future__ import annotations

import csv
import io
import json
import math
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .core import RelayError, utc_now
from .store import JobStore

FORMATS = ("json", "markdown", "csv")
_FORMAT_ALIASES = {"md": "markdown"}
SECONDS_PER_DAY = 86400.0
CSV_COLUMNS = (
    "backend", "jobs", "rounds", "gate_pass_rate", "avg_duration_ms", "median_duration_ms",
    "total_duration_ms", "total_credits", "total_cost_usd", "models",
)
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
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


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


def _is_link_or_junction(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(is_junction is not None and is_junction())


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


def _total_ms(samples: list[float]) -> int:
    return int(round(sum(samples)))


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


def _job_matches(job: dict[str, Any], backend: str | None) -> bool:
    if backend is None or job.get("backend") == backend:
        return True
    return any(item.get("backend") == backend for item in _rounds(job))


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
    owner = job.get("backend")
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
    checked = failed = worker_rounds = 0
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
        worker_rounds += int(_text(record.get("kind")) in REWORK_KINDS)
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
    acc.reworked_jobs += int(worker_rounds > 1)
    if timed:
        acc.job_durations.append(duration)
    _fallback_usage(job, backend, round_credits, round_cost, acc)
    acc.credits.merge(round_credits)
    acc.cost_usd.merge(round_cost)
    owner = backend if backend is not None else job.get("backend")
    if not _text(owner):
        owner = next((item.get("backend") for item in rounds if _text(item.get("backend"))), None)
    entry = acc.backend(owner)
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
        if _job_matches(job, backend) and (cutoff is None or _record_timestamp(job, path) >= cutoff):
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


# ---- Output rendering ----


def _md_inline(value: Any) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def _md_cell(value: Any) -> str:
    return _md_inline(value).replace("|", "\\|") or "-"


def _md_num(value: float | None, digits: int = 4) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def _md_rate(value: float | None, numerator: int, denominator: int) -> str:
    if value is None:
        return "-"
    return f"{value * 100:.2f}% ({numerator}/{denominator})"


def _overview_rows(summary: dict[str, Any]) -> list[tuple[str, str]]:
    return [
        ("Jobs", f"{summary.get('total_jobs', 0)} (skipped {summary.get('skipped_jobs', 0)})"),
        ("Flows", f"{summary.get('total_flows', 0)} (skipped {summary.get('skipped_flows', 0)})"),
        ("Rounds", str(summary.get("total_rounds", 0))),
        ("Gate pass rate (jobs)", _md_rate(summary.get("gate_pass_rate"), summary.get("gate_passed_jobs", 0), summary.get("gate_checked_jobs", 0))),
        (
            "Gate pass rate (rounds)",
            _md_rate(summary.get("round_gate_pass_rate"), summary.get("gate_passed_rounds", 0), summary.get("gate_checked_rounds", 0)),
        ),
        ("Rework rate", _md_rate(summary.get("rework_rate"), summary.get("reworked_jobs", 0), summary.get("total_jobs", 0))),
        ("Total duration (ms)", str(summary.get("total_duration_ms", 0))),
        (
            "Avg / median / p95 duration (ms)",
            f"{_md_num(summary.get('avg_duration_ms'), 2)} / {_md_num(summary.get('median_duration_ms'), 2)}"
            f" / {_md_num(summary.get('p95_duration_ms'), 2)}",
        ),
        ("Total credits", _md_num(summary.get("total_credits"))),
        ("Total cost (USD)", _md_num(summary.get("total_cost_usd"), 6)),
        ("Flows with all gates passed", f"{summary.get('flows_all_gates_passed', 0)}/{summary.get('total_flows', 0)}"),
        ("Flow steps", str(summary.get("flows_total_steps", 0))),
    ]


def _md_table(headers: tuple[str, ...], rows: list[list[str]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(":---" for _ in headers) + " |"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines


def _md_overview(stats: dict[str, Any]) -> list[str]:
    filters = _as_dict(stats.get("filters"))
    days, backend = filters.get("days"), filters.get("backend")
    window = "all time" if days is None else f"{days} day(s)"
    scope = "all backends" if backend is None else str(backend)
    lines = [
        "## relaypass stats",
        "",
        f"- Generated: {_md_inline(stats.get('generated_at'))}",
        f"- Window: {_md_inline(window)}",
        f"- Backend filter: {_md_inline(scope)}",
        "",
        "### Overview",
        "",
    ]
    summary = _as_dict(stats.get("summary"))
    lines += _md_table(("Metric", "Value"), [[name, value] for name, value in _overview_rows(summary)])
    lines += ["", "### Jobs by State", ""]
    states = _as_dict(summary.get("jobs_by_state"))
    if states:
        lines += _md_table(("State", "Jobs"), [[_md_cell(key), str(states[key])] for key in sorted(states)])
    else:
        lines.append("_No jobs recorded._")
    return lines


def _md_backends(stats: dict[str, Any]) -> list[str]:
    lines = ["", "### Per-Backend", ""]
    rows: list[list[str]] = []
    for item in stats.get("by_backend") or []:
        item = _as_dict(item)
        rows.append(
            [
                _md_cell(item.get("backend")),
                str(item.get("jobs", 0)),
                str(item.get("rounds", 0)),
                _md_rate(item.get("gate_pass_rate"), item.get("gate_passed_rounds", 0), item.get("gate_checked_rounds", 0)),
                _md_num(item.get("avg_duration_ms"), 2),
                _md_num(item.get("median_duration_ms"), 2),
                str(item.get("total_duration_ms", 0)),
                _md_num(item.get("total_credits")),
                _md_num(item.get("total_cost_usd"), 6),
                _md_cell(", ".join(str(model) for model in item.get("models") or [])),
            ]
        )
    if rows:
        lines += _md_table(
            ("Backend", "Jobs", "Rounds", "Gate pass rate", "Avg ms", "Median ms", "Total ms", "Credits", "Cost (USD)", "Models"),
            rows,
        )
    else:
        lines.append("_No backend activity recorded._")
    return lines


def _md_violations(stats: dict[str, Any]) -> list[str]:
    lines = ["", "### Top Gate Violations", ""]
    rows: list[list[str]] = []
    for item in stats.get("top_gate_violations") or []:
        item = _as_dict(item)
        rows.append([_md_cell(item.get("violation")), str(item.get("count", 0)), _md_cell(item.get("sample"))])
    if rows:
        lines += _md_table(("Violation", "Count", "Sample"), rows)
    else:
        lines.append("_No gate violations recorded._")
    return lines


def render_stats_markdown(stats: dict[str, Any]) -> str:
    """Render a paste-ready GitHub Flavored Markdown summary without any local absolute paths."""
    text = "\n".join(_md_overview(stats) + _md_backends(stats) + _md_violations(stats)).rstrip() + "\n"
    state_dir = stats.get("state_dir")
    if isinstance(state_dir, str) and state_dir:
        tokens = [state_dir]
        posix = Path(state_dir).as_posix()
        if posix != state_dir:
            tokens.append(posix)
        for token in tokens:
            text = text.replace(token, "<state_dir>")
    return text


def _csv_text(value: Any) -> str:
    text = str(value)
    return f"'{text}" if text.startswith(_CSV_FORMULA_PREFIXES) else text


def _csv_num(value: Any) -> str:
    return "" if value is None else str(value)


def render_stats_csv(stats: dict[str, Any]) -> str:
    """Render the per-backend table as RFC 4180-style CSV with spreadsheet formula prefixes neutralized."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for item in stats.get("by_backend") or []:
        item = _as_dict(item)
        writer.writerow(
            [
                _csv_text(item.get("backend") or ""),
                str(item.get("jobs", 0)),
                str(item.get("rounds", 0)),
                _csv_num(item.get("gate_pass_rate")),
                _csv_num(item.get("avg_duration_ms")),
                _csv_num(item.get("median_duration_ms")),
                str(item.get("total_duration_ms", 0)),
                _csv_num(item.get("total_credits")),
                _csv_num(item.get("total_cost_usd")),
                _csv_text("; ".join(str(model) for model in item.get("models") or [])),
            ]
        )
    return buffer.getvalue()


def _reject_linked_output(target: Path) -> None:
    linked = [str(path) for path in (target, *target.parents) if _is_link_or_junction(path)]
    if linked:
        raise RelayError("unsafe_path", f"Refusing to write through linked path(s): {', '.join(linked)}")


def format_stats_output(stats: dict[str, Any], *, fmt: str = "json", output_path: Path | None = None) -> dict[str, Any]:
    """Render collected stats as JSON, Markdown, or CSV text and optionally write it to disk."""
    raw_value = str(fmt or "").strip().lower()
    normalized = _FORMAT_ALIASES.get(raw_value, raw_value)
    if normalized not in FORMATS:
        raise RelayError("invalid_args", f"Unsupported stats format {fmt!r}; expected one of {', '.join(FORMATS)} (or 'md')")
    if normalized == "json":
        text = json.dumps(stats, ensure_ascii=False, indent=2) + "\n"
    elif normalized == "markdown":
        text = render_stats_markdown(stats)
    else:
        text = render_stats_csv(stats)
    resolved: str | None = None
    if output_path is not None:
        target = Path(output_path).absolute()
        _reject_linked_output(target)
        target = target.resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
        resolved = str(target)
    return {
        "format": normalized,
        "output_path": resolved,
        "bytes": len(text.encode("utf-8")),
        "content": text if output_path is None else None,
    }
