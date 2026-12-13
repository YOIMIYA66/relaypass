"""Live terminal dashboard over active job slots, recent jobs, and flow checkpoints."""

from __future__ import annotations

import json
import math
import sys
import time
from typing import Any, Callable, TextIO

from .core import RelayError, utc_now
from .events import should_use_ansi
from .flows_admin import list_flows
from .runner_admin import list_jobs_summary
from .store import JobStore

CLEAR_SCREEN = "\x1b[2J\x1b[H"
ANSI_RESET = "\x1b[0m"
GREEN = "\x1b[32m"
YELLOW = "\x1b[33m"
CYAN = "\x1b[36m"
RED = "\x1b[31m"
_STATE_COLORS = {
    "completed": GREEN,
    "accepted": GREEN,
    "running": CYAN,
    "awaiting_review": YELLOW,
    "gate_failed": RED,
    "verify_failed": RED,
    "error": RED,
    "blocked": RED,
    "budget_exceeded": RED,
}
_SLOT_COLUMNS = (("JOB ID", "job_id", 28), ("ROLE", "role", 9), ("PID", "pid", 7), ("STARTED", "started_at", 25))
_JOB_COLUMNS = (
    ("JOB ID", "job_id", 28),
    ("STATE", "state", 17),
    ("BACKEND", "backend", 13),
    ("ROLE", "role", 9),
    ("FILES", "touched_files_count", 5),
    ("UPDATED", "updated_at", 25),
)
_FLOW_COLUMNS = (
    ("FLOW ID", "flow_id", 28),
    ("COMPLETED", "completed_stages", 9),
    ("STEPS", "steps", 5),
    ("GATES", "gates", 6),
    ("UPDATED", "updated_at", 25),
)


def _require_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise RelayError("invalid_args", f"{name} must be an integer >= 1")
    return value


def _require_interval(value: Any) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise RelayError("invalid_args", "interval must be a finite number > 0")
    return float(value)


def collect_watch_snapshot(store: JobStore, *, limit: int = 15, flow_limit: int = 10) -> dict[str, Any]:
    _require_positive_int(limit, "limit")
    _require_positive_int(flow_limit, "flow_limit")
    summary = list_jobs_summary(store, limit=limit)
    active = summary["active_slots"] or {}
    flows = list_flows(store, limit=flow_limit)
    return {
        "timestamp": utc_now(),
        "state_dir": str(store.root),
        "max_concurrent": store.max_concurrent,
        "active_count": len(active),
        "active_slots": [{"job_id": job_id, **slot} for job_id, slot in sorted(active.items())],
        "jobs": [
            {
                "job_id": job["job_id"],
                "state": job.get("state"),
                "backend": job.get("backend"),
                "model": job.get("model"),
                "role": job.get("role"),
                "updated_at": job.get("updated_at"),
                "rounds_count": job.get("rounds_count"),
                "touched_files_count": job.get("touched_count"),
            }
            for job in summary["jobs"]
        ],
        "flows": flows["flows"],
        "flows_skipped": len(flows["skipped"]),
    }


def _cell(record: dict[str, Any], key: str, width: int) -> str:
    value = record.get(key)
    text = "" if value is None else str(value)
    if len(text) > width:
        text = text[: width - 1] + "…"
    return text.ljust(width)


def _render_header(columns: tuple[tuple[str, str, int], ...]) -> str:
    return "  ".join(title.ljust(width) for title, _key, width in columns).rstrip()


def _render_row(columns: tuple[tuple[str, str, int], ...], record: dict[str, Any], *, color: bool) -> str:
    cells: list[str] = []
    for _title, key, width in columns:
        cell = _cell(record, key, width)
        tint = _STATE_COLORS.get(str(record.get(key) or "")) if color and key == "state" else ""
        cells.append(f"{tint}{cell}{ANSI_RESET}" if tint else cell)
    return "  ".join(cells).rstrip()


def _header_line(snapshot: dict[str, Any]) -> str:
    return (
        f"relaypass watch  |  slots: {snapshot.get('active_count', 0)}/{snapshot.get('max_concurrent', 0)}"
        f"  |  jobs: {len(snapshot.get('jobs') or [])}"
        f"  |  flows: {len(snapshot.get('flows') or [])}  |  {snapshot.get('timestamp', '')}"
    )


def _render_slots(slots: list[dict[str, Any]]) -> list[str]:
    if not slots:
        return ["ACTIVE SLOTS", "(no active slots)", ""]
    lines = ["ACTIVE SLOTS", _render_header(_SLOT_COLUMNS)]
    lines.extend(_render_row(_SLOT_COLUMNS, slot, color=False) for slot in slots)
    return [*lines, ""]


def render_watch_table(snapshot: dict[str, Any], *, color: bool = False) -> str:
    jobs = snapshot.get("jobs") or []
    flows = [
        {**flow, "gates": "pass" if flow.get("all_gates_passed") else "FAIL"} for flow in snapshot.get("flows") or []
    ]
    lines = [_header_line(snapshot), "", *_render_slots(snapshot.get("active_slots") or [])]
    lines += ["RECENT JOBS", _render_header(_JOB_COLUMNS)]
    lines.extend(_render_row(_JOB_COLUMNS, job, color=color) for job in jobs)
    if flows:
        lines += ["", "RECENT FLOWS", _render_header(_FLOW_COLUMNS)]
        lines.extend(_render_row(_FLOW_COLUMNS, flow, color=False) for flow in flows)
    return "\n".join(lines) + "\n"


def _write_frame(out: TextIO, snapshot: dict[str, Any], *, fmt: str, ansi: bool) -> None:
    if fmt == "json":
        out.write(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")) + "\n")
    else:
        if ansi:
            out.write(CLEAR_SCREEN)
        out.write(render_watch_table(snapshot, color=ansi))
    out.flush()


def watch_loop(
    store: JobStore,
    *,
    stream: TextIO | None = None,
    once: bool = False,
    interval: float = 1.0,
    limit: int = 15,
    flow_limit: int = 10,
    fmt: str = "table",
    no_color: bool = False,
    max_ticks: int | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    if fmt not in ("table", "json"):
        raise RelayError("invalid_args", "fmt must be 'table' or 'json'")
    seconds = _require_interval(interval)
    _require_positive_int(limit, "limit")
    _require_positive_int(flow_limit, "flow_limit")
    if max_ticks is not None:
        _require_positive_int(max_ticks, "max_ticks")
    out = sys.stdout if stream is None else stream
    ansi = fmt == "table" and should_use_ansi(out) and not no_color
    sleep = sleep_fn if sleep_fn is not None else time.sleep
    ticks = 1 if once else max_ticks
    rendered = 0
    try:
        while ticks is None or rendered < ticks:
            snapshot = collect_watch_snapshot(store, limit=limit, flow_limit=flow_limit)
            _write_frame(out, snapshot, fmt=fmt, ansi=ansi)
            rendered += 1
            if ticks is not None and rendered >= ticks:
                break
            sleep(seconds)
    except KeyboardInterrupt:
        return 0
    return 0
