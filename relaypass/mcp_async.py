"""Non-blocking async delegation for long-running MCP tools plus poll/wait with disk persistence."""

from __future__ import annotations

import contextlib
import json
import math
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .core import RelayError, utc_now
from .process import get_process_born, pid_alive, same_born
from .store import ACTIVE_JOB_STATES, JobStore, _atomic_write_json, _retry_sharing_violation

MAX_WAIT_SECONDS = 25.0
DEFAULT_WAIT_SECONDS = 20.0
DEFAULT_MAX_EVENTS = 50
DEFAULT_MAX_DIFF_CHARS = 8000
DEFAULT_POLL_INTERVAL = 0.15
TERMINAL_TASK_STATES = frozenset({"completed", "failed", "aborted", "cancelled"})
DISPATCHABLE_TOOLS = frozenset(
    {"relaypass_start", "relaypass_reply", "relaypass_review", "relaypass_cycle", "relaypass_flow_run"}
)

EventCallback = Callable[[dict[str, Any]], None]
Executor = Callable[[dict[str, Any], EventCallback], dict[str, Any]]


@dataclass
class _LiveTask:
    condition: threading.Condition
    thread: threading.Thread | None = None
    next_seq: int = 1
    last_seq: int = 0
    done: bool = False


def _require_int(name: str, value: Any, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise RelayError("invalid_args", f"{name} must be an integer >= {minimum}")
    return value


class AsyncJobManager:
    """Thread-safe dispatcher backed by ``<state>/async_tasks`` metadata and NDJSON event logs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: dict[str, _LiveTask] = {}

    # ---- Paths & persistence ----

    def _tasks_dir(self, store: JobStore) -> Path:
        return store.root / "async_tasks"

    def _task_path(self, store: JobStore, task_id: str) -> Path:
        return self._tasks_dir(store) / f"{task_id}.json"

    def _events_path(self, store: JobStore, task_id: str) -> Path:
        return self._tasks_dir(store) / f"{task_id}.events.jsonl"

    def _read_record(self, store: JobStore, task_id: str) -> dict[str, Any] | None:
        path = self._task_path(store, task_id)
        try:
            raw = _retry_sharing_violation(lambda: path.read_text(encoding="utf-8"))
        except OSError:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _write_record(self, store: JobStore, record: dict[str, Any]) -> None:
        _atomic_write_json(self._task_path(store, record["task_id"]), record)

    def _update_record(self, store: JobStore, task_id: str, **changes: Any) -> dict[str, Any]:
        record = self._read_record(store, task_id) or {"task_id": task_id}
        record.update(changes)
        record["updated_at"] = utc_now()
        self._write_record(store, record)
        return record

    def _append_line(self, path: Path, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)

    def _count_events(self, path: Path) -> int:
        try:
            return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
        except OSError:
            return 0

    def _write_event(self, store: JobStore, task_id: str, event: dict[str, Any]) -> None:
        path = self._events_path(store, task_id)
        handle = self._get_live(task_id)
        payload = dict(event)
        if handle is not None:
            with handle.condition:
                seq = max(handle.next_seq, self._count_events(path) + 1)
                payload["seq"] = seq
                payload.setdefault("ts", utc_now())
                payload.setdefault("event", "event")
                handle.next_seq = seq + 1
                handle.last_seq = seq
                self._append_line(path, payload)
                handle.condition.notify_all()
            return
        payload["seq"] = self._count_events(path) + 1
        payload.setdefault("ts", utc_now())
        payload.setdefault("event", "event")
        self._append_line(path, payload)

    def _load_events(self, path: Path) -> list[dict[str, Any]]:
        try:
            raw = _retry_sharing_violation(lambda: path.read_text(encoding="utf-8"))
        except OSError:
            return []
        events: list[dict[str, Any]] = []
        for index, line in enumerate(raw.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            if isinstance(entry.get("seq"), bool) or not isinstance(entry.get("seq"), int):
                entry["seq"] = index
            events.append(entry)
        events.sort(key=lambda item: item["seq"])
        return events

    def _read_events(self, path: Path, cursor: int, max_events: int) -> tuple[list[dict[str, Any]], int, bool]:
        pending = [event for event in self._load_events(path) if event["seq"] > cursor]
        batch = pending[:max_events]
        next_cursor = batch[-1]["seq"] if batch else cursor
        return batch, next_cursor, len(pending) > len(batch)

    def _read_patch(self, path: Path, max_chars: int) -> tuple[str | None, bool]:
        if not path.is_file():
            return None, False
        try:
            text = _retry_sharing_violation(lambda: path.read_text(encoding="utf-8"))
        except OSError:
            return None, False
        if max_chars <= 0:
            return "", bool(text)
        if len(text) <= max_chars:
            return text, False
        return text[:max_chars], True

    # ---- Live registry ----

    def _get_live(self, task_id: str) -> _LiveTask | None:
        with self._lock:
            return self._live.get(task_id)

    # ---- Dispatch ----

    def dispatch(
        self, store: JobStore, *, tool: str, arguments: dict[str, Any], execute: Executor
    ) -> dict[str, Any]:
        if tool not in DISPATCHABLE_TOOLS:
            raise RelayError("invalid_args", f"Tool {tool!r} is not async-dispatchable")
        if not isinstance(arguments, dict):
            raise RelayError("invalid_args", "arguments must be a dict")
        exec_args = dict(arguments)
        task_id, job_id, flow_id = self._prepare_exec(store, tool, exec_args)
        created_at = utc_now()
        record = {
            "task_id": task_id, "tool": tool, "job_id": job_id, "flow_id": flow_id,
            "status": "queued", "created_at": created_at, "updated_at": created_at,
            "finished_at": None, "runner_pid": os.getpid(),
            "runner_born": get_process_born(os.getpid()), "result": None, "error": None,
        }
        handle = _LiveTask(condition=threading.Condition())
        with self._lock:
            existing = self._live.get(task_id)
            if existing is not None and not existing.done:
                raise RelayError("task_already_running", f"Async task {task_id!r} is already running")
            self._live[task_id] = handle
        try:
            self._write_record(store, record)
            self._write_event(store, task_id, {"event": "task_queued"})
            thread = threading.Thread(
                target=self._run_task, args=(store, task_id, handle, execute, exec_args), daemon=True
            )
            handle.thread = thread
            thread.start()
        except BaseException:
            with self._lock:
                if self._live.get(task_id) is handle:
                    self._live.pop(task_id, None)
            raise
        return {
            "task_id": task_id, "tool": tool, "job_id": job_id, "flow_id": flow_id,
            "status": "queued", "created_at": created_at,
        }

    def _prepare_exec(
        self, store: JobStore, tool: str, exec_args: dict[str, Any]
    ) -> tuple[str, str | None, str | None]:
        explicit = exec_args.get("job_id") or exec_args.get("flow_id")
        if explicit is None:
            task_id = store.make_job_id(f"async-{tool.removeprefix('relaypass_')}")
        elif not isinstance(explicit, str) or not explicit:
            raise RelayError("invalid_args", "job_id/flow_id must be a non-empty string")
        else:
            task_id = store.validate_job_id(explicit)
        if tool in ("relaypass_start", "relaypass_cycle"):
            job_id = str(exec_args.get("job_id") or task_id)
            exec_args["job_id"] = job_id
            return task_id, job_id, None
        if tool == "relaypass_flow_run":
            flow_id = str(exec_args.get("flow_id") or task_id)
            exec_args["flow_id"] = flow_id
            return task_id, None, flow_id
        raw_job = exec_args.get("job_id")
        return task_id, (raw_job if isinstance(raw_job, str) and raw_job else None), None

    def _run_task(
        self, store: JobStore, task_id: str, handle: _LiveTask, execute: Executor, exec_args: dict[str, Any]
    ) -> None:
        def on_event(event: dict[str, Any]) -> None:
            if isinstance(event, dict):
                self._write_event(store, task_id, event)

        self._update_record(store, task_id, status="running")
        self._write_event(store, task_id, {"event": "task_started"})
        try:
            result = execute(exec_args, on_event)
        except RelayError as exc:
            self._finish(store, task_id, "failed", error=exc.to_dict(), event_name="task_failed")
        except Exception as exc:  # noqa: BLE001 - surface any executor failure as structured state
            self._finish(
                store,
                task_id,
                "failed",
                error={"code": "unexpected_error", "message": str(exc)},
                event_name="task_failed",
            )
        else:
            self._finish(store, task_id, "completed", result=result, event_name="task_completed")
        finally:
            with handle.condition:
                handle.done = True
                handle.condition.notify_all()
            with self._lock:
                if self._live.get(task_id) is handle:
                    self._live.pop(task_id, None)

    def _finish(
        self,
        store: JobStore,
        task_id: str,
        status: str,
        *,
        result: Any = None,
        error: dict[str, Any] | None = None,
        event_name: str,
    ) -> None:
        self._update_record(
            store,
            task_id,
            status=status,
            finished_at=utc_now(),
            result=result,
            error=error,
        )
        event: dict[str, Any] = {"event": event_name, "status": status}
        if error is not None:
            event["error"] = error
        self._write_event(store, task_id, event)

    # ---- Poll ----

    def poll(
        self,
        store: JobStore,
        *,
        task_id: str,
        cursor: int = 0,
        max_events: int = DEFAULT_MAX_EVENTS,
        max_diff_chars: int = DEFAULT_MAX_DIFF_CHARS,
    ) -> dict[str, Any]:
        store.validate_job_id(task_id)
        cursor = _require_int("cursor", cursor, 0)
        max_events = _require_int("max_events", max_events, 1)
        max_diff_chars = _require_int("max_diff_chars", max_diff_chars, 0)
        if self._task_path(store, task_id).is_file():
            return self._poll_task(store, task_id, cursor, max_events, max_diff_chars)
        if store.job_file(task_id).is_file():
            return self._poll_job_fallback(store, task_id, cursor, max_events, max_diff_chars)
        raise RelayError("task_not_found", f"Async task or job {task_id!r} not found")

    def _poll_task(
        self, store: JobStore, task_id: str, cursor: int, max_events: int, max_diff_chars: int
    ) -> dict[str, Any]:
        record = self._read_record(store, task_id) or {"task_id": task_id, "status": "aborted"}
        record = self._reconcile_dead_task(store, task_id, record)
        events, next_cursor, has_more = self._read_events(
            self._events_path(store, task_id), cursor, max_events
        )
        status = record.get("status")
        done = status in TERMINAL_TASK_STATES
        job_fields = self._job_fields(
            store, record.get("job_id"), reconcile=done, max_diff_chars=max_diff_chars
        )
        payload: dict[str, Any] = {
            "task_id": task_id, "tool": record.get("tool"), "status": status, "done": done,
            "job_id": record.get("job_id"), "flow_id": record.get("flow_id"),
            "cursor": cursor, "next_cursor": next_cursor, "has_more_events": has_more,
            "events": events, "result": record.get("result"), "error": record.get("error"),
            "created_at": record.get("created_at"), "updated_at": record.get("updated_at"),
            "finished_at": record.get("finished_at"),
        }
        payload.update(job_fields)
        return payload

    def _poll_job_fallback(
        self, store: JobStore, task_id: str, cursor: int, max_events: int, max_diff_chars: int
    ) -> dict[str, Any]:
        with contextlib.suppress(RelayError):
            store.reconcile_job(task_id, grace_seconds=2.0)
        job = store.load_job(task_id)
        job_dir = store.job_dir(task_id)
        events, next_cursor, has_more = self._read_events(job_dir / "events.jsonl", cursor, max_events)
        excerpt, truncated = self._read_patch(job_dir / "changes.patch", max_diff_chars)
        job_state = job.get("state")
        return {
            "task_id": task_id, "tool": job.get("tool"), "status": job_state,
            "done": job_state not in ACTIVE_JOB_STATES, "job_id": task_id,
            "flow_id": job.get("flow_id"), "job_state": job_state,
            "rounds_count": len(job.get("rounds") or []), "cursor": cursor,
            "next_cursor": next_cursor, "has_more_events": has_more, "events": events,
            "gate_details": job.get("error") or job.get("gate_details"),
            "last_verify": job.get("last_verify"), "last_review": job.get("last_review"),
            "diff_excerpt": excerpt, "diff_truncated": truncated, "result": None,
            "error": job.get("last_error") or job.get("error"),
            "created_at": job.get("created_at"), "updated_at": job.get("updated_at"),
            "finished_at": job.get("finished_at"),
        }

    def _job_fields(self, store: JobStore, job_id: Any, *, reconcile: bool, max_diff_chars: int) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "job_state": None, "rounds_count": None, "last_verify": None, "last_review": None,
            "gate_details": None, "diff_excerpt": None, "diff_truncated": False,
        }
        if not isinstance(job_id, str) or not job_id:
            return fields
        try:
            job_file = store.job_file(job_id)
        except RelayError:
            return fields
        if not job_file.is_file():
            return fields
        if reconcile:
            with contextlib.suppress(RelayError):
                store.reconcile_job(job_id, grace_seconds=2.0)
        job = store.load_job(job_id)
        fields["job_state"] = job.get("state")
        fields["rounds_count"] = len(job.get("rounds") or [])
        fields["last_verify"] = job.get("last_verify")
        fields["last_review"] = job.get("last_review")
        fields["gate_details"] = job.get("error") or job.get("gate_details")
        excerpt, truncated = self._read_patch(
            store.job_dir(job_id) / "changes.patch", max_diff_chars
        )
        fields["diff_excerpt"] = excerpt
        fields["diff_truncated"] = truncated
        return fields

    def _reconcile_dead_task(
        self, store: JobStore, task_id: str, record: dict[str, Any]
    ) -> dict[str, Any]:
        if record.get("status") not in ("queued", "running"):
            return record
        handle = self._get_live(task_id)
        if handle is not None:
            if handle.thread is None or handle.thread.is_alive():
                return record
        elif self._task_runner_alive(record):
            return record
        now = utc_now()
        aborted = dict(record)
        aborted.update(
            {
                "status": "aborted", "updated_at": now, "finished_at": now,
                "error": {
                    "code": "runner_exited",
                    "message": "Background async runner exited before completion",
                },
            }
        )
        self._write_record(store, aborted)
        self._write_event(store, task_id, {"event": "task_aborted", "error": aborted["error"]})
        return aborted

    def _task_runner_alive(self, record: dict[str, Any]) -> bool:
        pid = record.get("runner_pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not pid_alive(pid):
            return False
        recorded_born = record.get("runner_born")
        current_born = get_process_born(pid)
        return recorded_born is None or current_born is None or same_born(recorded_born, current_born)

    # ---- Wait / list ----

    def wait(
        self,
        store: JobStore,
        *,
        task_id: str,
        cursor: int = 0,
        max_wait_seconds: float = DEFAULT_WAIT_SECONDS,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        max_events: int = DEFAULT_MAX_EVENTS,
        max_diff_chars: int = DEFAULT_MAX_DIFF_CHARS,
    ) -> dict[str, Any]:
        max_wait = self._validate_wait(max_wait_seconds)
        cursor = _require_int("cursor", cursor, 0)
        max_events = _require_int("max_events", max_events, 1)
        max_diff_chars = _require_int("max_diff_chars", max_diff_chars, 0)
        interval = poll_interval if isinstance(poll_interval, (int, float)) and poll_interval > 0 else 0.05
        started = time.monotonic()
        deadline = started + max_wait
        last = self.poll(
            store, task_id=task_id, cursor=cursor, max_events=max_events, max_diff_chars=max_diff_chars
        )
        if last["done"] or last["events"]:
            return {**last, "timed_out": False, "waited_ms": self._elapsed_ms(started)}
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            handle = self._get_live(task_id)
            if handle is not None:
                with handle.condition:
                    if handle.last_seq <= last["next_cursor"] and not handle.done:
                        handle.condition.wait(timeout=min(remaining, max(float(interval), 0.01)))
            else:
                time.sleep(min(remaining, float(interval)))
            last = self.poll(
                store,
                task_id=task_id,
                cursor=cursor,
                max_events=max_events,
                max_diff_chars=max_diff_chars,
            )
            if last["done"] or last["events"]:
                return {**last, "timed_out": False, "waited_ms": self._elapsed_ms(started)}
        final = self.poll(
            store, task_id=task_id, cursor=cursor, max_events=max_events, max_diff_chars=max_diff_chars
        )
        timed_out = not (final["done"] or final["events"])
        return {**final, "timed_out": timed_out, "waited_ms": self._elapsed_ms(started)}

    def _validate_wait(self, max_wait_seconds: Any) -> float:
        if isinstance(max_wait_seconds, bool) or not isinstance(max_wait_seconds, (int, float)):
            raise RelayError(
                "invalid_args", f"max_wait_seconds must satisfy 0 < value <= {MAX_WAIT_SECONDS}"
            )
        value = float(max_wait_seconds)
        if not math.isfinite(value) or value <= 0 or value > MAX_WAIT_SECONDS:
            raise RelayError(
                "invalid_args", f"max_wait_seconds must satisfy 0 < value <= {MAX_WAIT_SECONDS}"
            )
        return value

    @staticmethod
    def _elapsed_ms(started: float) -> int:
        return int((time.monotonic() - started) * 1000)

    def list_tasks(self, store: JobStore, *, limit: int = 30) -> list[dict[str, Any]]:
        limit = _require_int("limit", limit, 0)
        root = self._tasks_dir(store)
        if not root.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for path in root.glob("*.json"):
            def _read_text(target: Path = path) -> str:
                return target.read_text(encoding="utf-8")

            try:
                record = json.loads(_retry_sharing_violation(_read_text))
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict) or not isinstance(record.get("task_id"), str):
                continue
            out.append(
                {
                    key: record.get(key)
                    for key in ("task_id", "tool", "job_id", "flow_id", "status", "created_at", "updated_at", "finished_at")
                }
            )
        out.sort(key=lambda item: item.get("updated_at") or item.get("created_at") or "", reverse=True)
        return out[:limit]
