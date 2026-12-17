"""Live terminal dashboard over active job slots, recent jobs, and flow checkpoints."""

from __future__ import annotations

import contextlib
import json
import math
import sys
import time
from pathlib import Path
from typing import Any, Callable, TextIO

from .core import RelayError, utc_now
from .events import should_use_ansi
from .flows_admin import list_flows
from .hub_store import HubStore
from .notify import TicketNotifier
from .runner_admin import list_jobs_summary
from .runner_common import _is_link_or_junction
from .store import JobStore

CLEAR_SCREEN = "\x1b[2J\x1b[H"
ANSI_RESET = "\x1b[0m"
GREEN = "\x1b[32m"
YELLOW = "\x1b[33m"
CYAN = "\x1b[36m"
RED = "\x1b[31m"
EVENTS_LOG_NAME = "events.jsonl"
MAX_EVENT_DETAILS_CHARS = 120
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
    ("PHASE", "phase", 18),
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
_EVENT_COLUMNS = (("TS", "ts", 32), ("EVENT", "event", 18))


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


def _read_events_log(events_path: Path, limit: int) -> list[dict[str, Any]]:
    """Return up to `limit` most recent valid events; unreadable or symlinked logs yield no events."""
    if _is_link_or_junction(events_path):
        return []
    try:
        raw = events_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events[-limit:]


def _optional_text(value: Any) -> str | None:
    return None if value is None else str(value)


def _optional_float(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _job_telemetry(job: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
    duration_ms = 0
    for record in _as_list(job.get("rounds")):
        duration = record.get("duration_ms") if isinstance(record, dict) else None
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            duration_ms += max(0, int(duration))
    raw_summary = job.get("credits_summary")
    summary: dict[str, Any] = raw_summary if isinstance(raw_summary, dict) else {}
    latest = events[-1] if events else {}
    return {
        "phase": _optional_text(latest.get("event")),
        "phase_ts": _optional_text(latest.get("ts")),
        "duration_ms": duration_ms,
        "credits": _optional_float(summary.get("total_credits")),
        "cost_usd": _optional_float(summary.get("total_cost_usd")),
    }


def _read_job_events(store: JobStore, job_id: str, limit: int) -> list[dict[str, Any]]:
    with contextlib.suppress(RelayError, OSError):
        return _read_events_log(store.job_dir(job_id) / EVENTS_LOG_NAME, limit)
    return []


def _job_telemetry_for(store: JobStore, job_id: str) -> dict[str, Any]:
    """Best-effort telemetry for the dashboard; unreadable jobs or event logs fall back to empty values."""
    job: dict[str, Any] = {}
    with contextlib.suppress(RelayError, OSError, ValueError):
        job = store.load_job(job_id)
    return _job_telemetry(job, _read_job_events(store, job_id, 1))


def _job_row(store: JobStore, job: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": job["job_id"],
        "state": job.get("state"),
        "backend": job.get("backend"),
        "model": job.get("model"),
        "role": job.get("role"),
        "updated_at": job.get("updated_at"),
        "rounds_count": job.get("rounds_count"),
        "touched_files_count": job.get("touched_count"),
        **_job_telemetry_for(store, job["job_id"]),
    }


def collect_watch_snapshot(store: JobStore, *, limit: int = 15, flow_limit: int = 10) -> dict[str, Any]:
    _require_positive_int(limit, "limit")
    _require_positive_int(flow_limit, "flow_limit")
    summary = list_jobs_summary(store, limit=limit)
    active = summary["active_slots"] or {}
    flows = list_flows(store, limit=flow_limit)
    hub_counts = _hub_pending_counts(store)
    return {
        "timestamp": utc_now(),
        "state_dir": str(store.root),
        "max_concurrent": store.max_concurrent,
        "active_count": len(active),
        "active_slots": [{"job_id": job_id, **slot} for job_id, slot in sorted(active.items())],
        "jobs": [_job_row(store, job) for job in summary["jobs"]],
        "flows": flows["flows"],
        "flows_skipped": len(flows["skipped"]),
        **hub_counts,
    }


def _hub_pending_counts(store: JobStore) -> dict[str, int]:
    db_path = store.root / "hub.db"
    if not db_path.is_file() or _is_link_or_junction(db_path):
        return {"hub_pending_decisions": 0, "hub_pending_approvals": 0}
    try:
        info = HubStore(store.root).summary()
        return {
            "hub_pending_decisions": int(info.get("pending_decisions", 0)),
            "hub_pending_approvals": int(info.get("pending_approvals", 0)),
        }
    except Exception:  # noqa: BLE001 - watch stays resilient if hub.db is corrupt/locked
        return {"hub_pending_decisions": 0, "hub_pending_approvals": 0}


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
    pending_dec = int(snapshot.get("hub_pending_decisions") or 0)
    pending_apr = int(snapshot.get("hub_pending_approvals") or 0)
    hub_badge = (
        f"  |  hub: {pending_dec} dec / {pending_apr} apr"
        if (pending_dec or pending_apr)
        else ""
    )
    return (
        f"relaypass watch  |  slots: {snapshot.get('active_count', 0)}/{snapshot.get('max_concurrent', 0)}"
        f"  |  jobs: {len(snapshot.get('jobs') or [])}"
        f"  |  flows: {len(snapshot.get('flows') or [])}{hub_badge}  |  {snapshot.get('timestamp', '')}"
    )


def _render_slots(slots: list[dict[str, Any]]) -> list[str]:
    if not slots:
        return ["ACTIVE SLOTS", "(no active slots)", ""]
    lines = ["ACTIVE SLOTS", _render_header(_SLOT_COLUMNS)]
    lines.extend(_render_row(_SLOT_COLUMNS, slot, color=False) for slot in slots)
    return [*lines, ""]


def render_watch_table(snapshot: dict[str, Any], *, color: bool = False) -> str:
    jobs = [{**job, "phase": job.get("phase") or "-"} for job in snapshot.get("jobs") or []]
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


def collect_job_watch_snapshot(store: JobStore, job_id: str, *, event_limit: int = 20) -> dict[str, Any]:
    _require_positive_int(event_limit, "event_limit")
    job = store.load_job(job_id)
    events = _read_job_events(store, job_id, event_limit)
    telemetry = _job_telemetry(job, events)
    return {
        "timestamp": utc_now(),
        "state_dir": str(store.root),
        "job_id": job_id,
        "state": job.get("state"),
        "phase": telemetry["phase"],
        "backend": job.get("backend"),
        "model": job.get("model"),
        "effort": job.get("effort"),
        "role": job.get("role"),
        "active_slot": store.get_active_slot(job_id),
        "rounds_count": len(_as_list(job.get("rounds"))),
        "touched_files_count": len(_as_list(job.get("touched_files"))),
        "duration_ms": telemetry["duration_ms"],
        "credits": telemetry["credits"],
        "cost_usd": telemetry["cost_usd"],
        "updated_at": job.get("updated_at"),
        "events": events,
    }


def _value_text(value: Any) -> str:
    return "-" if value is None or value == "" else str(value)


def _tinted(text: str, *, color: bool) -> str:
    tint = _STATE_COLORS.get(text) if color else ""
    return f"{tint}{text}{ANSI_RESET}" if tint else text


def _event_details(event: dict[str, Any]) -> str:
    parts = []
    for key, value in event.items():
        if key not in ("ts", "event"):
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            parts.append(f"{key}={text}")
    details = " ".join(parts)
    return details if len(details) <= MAX_EVENT_DETAILS_CHARS else details[: MAX_EVENT_DETAILS_CHARS - 1] + "…"


def _render_events(events: list[dict[str, Any]]) -> list[str]:
    if not events:
        return ["PHASE EVENTS", "(no phase events recorded)"]
    lines = ["PHASE EVENTS", f"{_render_header(_EVENT_COLUMNS)}  DETAILS"]
    for event in events:
        stamp = _value_text(event.get("ts"))[:31].ljust(32)
        name = _value_text(event.get("event"))[:17].ljust(18)
        lines.append(f"{stamp}  {name}  {_event_details(event)}".rstrip())
    return lines


def render_job_watch(snapshot: dict[str, Any], *, color: bool = False) -> str:
    """Render the single-job live view: job metrics plus the recent phase-event timeline."""
    slot = snapshot.get("active_slot") or {}
    active = f"pid {slot.get('pid')} (role {slot.get('role')}, started {slot.get('started_at')})" if slot else "none"
    lines = [
        f"relaypass watch --job {snapshot.get('job_id')}  |  {snapshot.get('timestamp', '')}",
        "",
        f"  state: {_tinted(_value_text(snapshot.get('state')), color=color)}"
        f"  |  phase: {_value_text(snapshot.get('phase'))}  |  updated: {_value_text(snapshot.get('updated_at'))}",
        f"  backend/model: {_value_text(snapshot.get('backend'))} / {_value_text(snapshot.get('model'))}"
        f"  |  effort: {_value_text(snapshot.get('effort'))}  |  role: {_value_text(snapshot.get('role'))}",
        f"  active slot: {active}",
        f"  rounds: {_value_text(snapshot.get('rounds_count'))}  |  files: {_value_text(snapshot.get('touched_files_count'))}"
        f"  |  duration: {_value_text(snapshot.get('duration_ms'))} ms  |  credits: {_value_text(snapshot.get('credits'))}"
        f"  |  cost_usd: {_value_text(snapshot.get('cost_usd'))}",
        "",
        *_render_events(snapshot.get("events") or []),
    ]
    return "\n".join(lines) + "\n"


def _write_frame(
    out: TextIO, snapshot: dict[str, Any], *, fmt: str, ansi: bool, render: Callable[..., str]
) -> None:
    if fmt == "json":
        out.write(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")) + "\n")
    else:
        if ansi:
            out.write(CLEAR_SCREEN)
        out.write(render(snapshot, color=ansi))
    out.flush()


def watch_loop(
    store: JobStore,
    *,
    notify: bool = False,
    stream: TextIO | None = None,
    once: bool = False,
    interval: float = 1.0,
    limit: int = 15,
    flow_limit: int = 10,
    fmt: str = "table",
    no_color: bool = False,
    max_ticks: int | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    job_id: str | None = None,
    event_limit: int = 20,
) -> int:
    if fmt not in ("table", "json"):
        raise RelayError("invalid_args", "fmt must be 'table' or 'json'")
    seconds = _require_interval(interval)
    _require_positive_int(limit, "limit")
    _require_positive_int(flow_limit, "flow_limit")
    _require_positive_int(event_limit, "event_limit")
    if max_ticks is not None:
        _require_positive_int(max_ticks, "max_ticks")
    out = sys.stdout if stream is None else stream
    ansi = fmt == "table" and should_use_ansi(out) and not no_color
    sleep = sleep_fn if sleep_fn is not None else time.sleep
    single = job_id is not None
    ticks = 1 if once else max_ticks
    notifier = None
    if notify and not _is_link_or_junction(store.root / "hub.db"):
        with contextlib.suppress(Exception):
            notifier = TicketNotifier(HubStore(store.root))
    rendered = 0
    try:
        while ticks is None or rendered < ticks:
            snapshot = (
                collect_job_watch_snapshot(store, job_id, event_limit=event_limit)
                if job_id is not None
                else collect_watch_snapshot(store, limit=limit, flow_limit=flow_limit)
            )
            _write_frame(
                out, snapshot, fmt=fmt, ansi=ansi, render=render_job_watch if single else render_watch_table
            )
            if notifier is not None:
                notifier.poll()
            rendered += 1
            if ticks is not None and rendered >= ticks:
                break
            sleep(seconds)
    except KeyboardInterrupt:
        return 0
    return 0
