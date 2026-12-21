"""Non-blocking async delegation for long-running MCP tools plus poll/wait with disk persistence."""

from __future__ import annotations

import contextlib
import hashlib as hashlib
import json as json
import math as math
import os
import threading
import time
from dataclasses import dataclass as dataclass
from datetime import datetime as datetime, timezone as timezone
from pathlib import Path as Path
from typing import Any, Callable

from .core import RelayError, utc_now
from .mcp_async_store import (
    MAX_WAIT_SECONDS as MAX_WAIT_SECONDS,
    _AsyncTaskStore,
    _LiveTask,
    _compute_elapsed_ms,
    _parse_utc as _parse_utc,
    _request_hash,
    _require_int,
    _validate_idempotency_key,
)
from .mcp_policy import FlowCache
from .process import get_process_born, pid_alive as pid_alive, same_born as same_born
from .store import ACTIVE_JOB_STATES, JobStore, _atomic_write_json, _retry_sharing_violation as _retry_sharing_violation

DEFAULT_WAIT_SECONDS = 20.0
DEFAULT_MAX_EVENTS = 50
DEFAULT_MAX_DIFF_CHARS = 8000
DEFAULT_POLL_INTERVAL = 0.15
TERMINAL_TASK_STATES = frozenset({"completed", "failed", "aborted", "cancelled"})
DISPATCHABLE_TOOLS = frozenset(
    {"relaypass_start", "relaypass_reply", "relaypass_review", "relaypass_cycle", "relaypass_flow_run"}
)

EventCallback = Callable[[dict[str, Any]], None]
Executor = Callable[..., dict[str, Any]]


class AsyncJobManager(_AsyncTaskStore):
    """Thread-safe dispatcher backed by ``<state>/async_tasks`` metadata and NDJSON event logs."""

    # ---- Dispatch ----

    def dispatch(
        self,
        store: JobStore,
        *,
        tool: str,
        arguments: dict[str, Any],
        execute: Executor,
        idempotency_key: str | None = None,
        flow_cache: FlowCache | None = None,
    ) -> dict[str, Any]:
        if tool not in DISPATCHABLE_TOOLS:
            raise RelayError("invalid_args", f"Tool {tool!r} is not async-dispatchable")
        if not isinstance(arguments, dict):
            raise RelayError("invalid_args", "arguments must be a dict")
        if idempotency_key is not None:
            idempotency_key = _validate_idempotency_key(idempotency_key)
        request_hash = _request_hash(tool, arguments)
        exec_args = dict(arguments)
        with self._lock:
            idem_path = (
                self._idempotency_path(store, idempotency_key)
                if idempotency_key is not None
                else None
            )
            if idempotency_key is not None and idem_path is not None:
                mapping = self._read_json(idem_path)
                if mapping is not None:
                    mapped_id = mapping.get("task_id")
                    valid_id: str | None = None
                    existing_record: dict[str, Any] | None = None
                    if isinstance(mapped_id, str) and mapped_id:
                        with contextlib.suppress(RelayError):
                            valid_id = store.validate_job_id(mapped_id)
                            existing_record = self._read_record(store, valid_id)
                    if existing_record is not None and valid_id is not None:
                        if mapping.get("request_hash") != request_hash:
                            raise RelayError(
                                "idempotency_conflict",
                                f"idempotency_key {idempotency_key!r} was already used with different arguments",
                            )
                        if existing_record.get("idempotency_key") != idempotency_key or existing_record.get("tool") != tool:
                            raise RelayError("idempotency_conflict", "The original task record has been superseded")
                        existing_record = self._reconcile_dead_task(store, valid_id, existing_record)
                        return {
                            "task_id": existing_record["task_id"],
                            "tool": existing_record.get("tool"),
                            "job_id": existing_record.get("job_id"),
                            "flow_id": existing_record.get("flow_id"),
                            "status": existing_record.get("status"),
                            "created_at": existing_record.get("created_at"),
                            "idempotency_key": idempotency_key,
                            "deduplicated": True,
                        }
            task_id, job_id, flow_id = self._prepare_exec(store, tool, exec_args)
            created_at = utc_now()
            record: dict[str, Any] = {
                "task_id": task_id, "tool": tool, "job_id": job_id, "flow_id": flow_id,
                "status": "queued", "created_at": created_at, "updated_at": created_at,
                "finished_at": None, "runner_pid": os.getpid(),
                "runner_born": get_process_born(os.getpid()), "result": None, "error": None,
            }
            if idempotency_key is not None:
                record["idempotency_key"] = idempotency_key
            handle = _LiveTask(condition=threading.Condition())
            existing = self._live.get(task_id)
            if existing is not None and not existing.done:
                raise RelayError("task_already_running", f"Async task {task_id!r} is already running")
            self._live[task_id] = handle
            mapping_written = False
            try:
                self._write_record(store, record)
                if idempotency_key is not None and idem_path is not None:
                    _atomic_write_json(
                        idem_path,
                        {
                            "idempotency_key": idempotency_key,
                            "request_hash": request_hash,
                            "task_id": task_id,
                            "created_at": created_at,
                        },
                    )
                    mapping_written = True
                self._write_event(store, task_id, {"event": "task_queued"})
                thread = threading.Thread(
                    target=self._run_task,
                    args=(store, task_id, handle, execute, exec_args, flow_cache),
                    daemon=True,
                )
                handle.thread = thread
                thread.start()
            except BaseException:
                if self._live.get(task_id) is handle:
                    self._live.pop(task_id, None)
                if mapping_written and idem_path is not None:
                    with contextlib.suppress(OSError):
                        idem_path.unlink(missing_ok=True)
                raise
        result: dict[str, Any] = {
            "task_id": task_id, "tool": tool, "job_id": job_id, "flow_id": flow_id,
            "status": "queued", "created_at": created_at, "deduplicated": False,
        }
        if idempotency_key is not None:
            result["idempotency_key"] = idempotency_key
        return result

    def _run_task(
        self,
        store: JobStore,
        task_id: str,
        handle: _LiveTask,
        execute: Executor,
        exec_args: dict[str, Any],
        flow_cache: FlowCache | None = None,
    ) -> None:
        def on_event(event: dict[str, Any]) -> None:
            if isinstance(event, dict):
                self._write_event(store, task_id, event)

        try:
            self._update_record(store, task_id, status="running")
            self._write_event(store, task_id, {"event": "task_started"})
            result = (
                execute(exec_args, on_event, flow_cache=flow_cache)
                if flow_cache is not None
                else execute(exec_args, on_event)
            )
        except RelayError as exc:
            if exc.code == "job_cancelled":
                self._finish(store, task_id, "cancelled", error=exc.to_dict(), event_name="task_cancelled")
            else:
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
            if isinstance(result, dict) and result.get("state") == "cancelled":
                self._finish(store, task_id, "cancelled", result=result, event_name="task_cancelled")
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
        event: dict[str, Any] = {"event": event_name, "status": status}
        if error is not None:
            event["error"] = error
        self._write_event(store, task_id, event)
        self._update_record(
            store,
            task_id,
            status=status,
            finished_at=utc_now(),
            result=result,
            error=error,
        )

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
            "elapsed_ms": _compute_elapsed_ms(
                record.get("created_at"), record.get("finished_at"), done=done
            ),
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
        done = job_state not in ACTIVE_JOB_STATES
        return {
            "task_id": task_id, "tool": job.get("tool"), "status": job_state,
            "done": done, "job_id": task_id,
            "flow_id": job.get("flow_id"), "job_state": job_state,
            "rounds_count": len(job.get("rounds") or []), "cursor": cursor,
            "next_cursor": next_cursor, "has_more_events": has_more, "events": events,
            "gate_details": job.get("error") or job.get("gate_details"),
            "last_verify": job.get("last_verify"), "last_review": job.get("last_review"),
            "diff_excerpt": excerpt, "diff_truncated": truncated, "result": None,
            "error": job.get("last_error") or job.get("error"),
            "created_at": job.get("created_at"), "updated_at": job.get("updated_at"),
            "finished_at": job.get("finished_at"),
            "elapsed_ms": _compute_elapsed_ms(
                job.get("created_at"), job.get("finished_at"), done=done
            ),
        }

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

    @staticmethod
    def _elapsed_ms(started: float) -> int:
        return int((time.monotonic() - started) * 1000)
