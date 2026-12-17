"""Async task records, live handles, event cursors, and runner reconciliation."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .core import RelayError, utc_now
from .process import get_process_born, pid_alive, same_born
from .store import JobStore, _atomic_write_json, _retry_sharing_violation

MAX_WAIT_SECONDS = 25.0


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


def _validate_idempotency_key(key: Any) -> str:
    if not isinstance(key, str) or not 1 <= len(key) <= 128:
        raise RelayError("invalid_args", "idempotency_key must be a string of length 1..128")
    if any(ch.isspace() for ch in key) or not all(ch.isprintable() and ord(ch) >= 32 for ch in key):
        raise RelayError("invalid_args", "idempotency_key must contain printable non-whitespace characters")
    return key


def _request_hash(tool: str, arguments: dict[str, Any]) -> str:
    try:
        payload = json.dumps(
            {"tool": tool, "arguments": arguments},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
    except (TypeError, ValueError) as exc:
        raise RelayError("invalid_args", f"arguments must be JSON-serializable: {exc}") from exc
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _compute_elapsed_ms(created_at: Any, finished_at: Any, *, done: bool) -> int | None:
    start = _parse_utc(created_at)
    if start is None:
        return None
    end = _parse_utc(finished_at) if done else None
    if end is None:
        end = datetime.now(timezone.utc)
    return max(0, int((end - start).total_seconds() * 1000))


class _AsyncTaskStore:
    """Keep the live registry and persisted tasks under the same manager lock."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._live: dict[str, _LiveTask] = {}

    # ---- Paths & persistence ----

    def _tasks_dir(self, store: JobStore) -> Path:
        return store.root / "async_tasks"

    def _task_path(self, store: JobStore, task_id: str) -> Path:
        return self._tasks_dir(store) / f"{task_id}.json"

    def _events_path(self, store: JobStore, task_id: str) -> Path:
        return self._tasks_dir(store) / f"{task_id}.events.jsonl"

    def _read_record(self, store: JobStore, task_id: str) -> dict[str, Any] | None:
        return self._read_json(self._task_path(store, task_id))

    def _read_json(self, path: Path) -> dict[str, Any] | None:
        try:
            raw = _retry_sharing_violation(lambda: path.read_text(encoding="utf-8"))
        except OSError:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _idempotency_path(self, store: JobStore, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self._tasks_dir(store) / "idempotency" / f"{digest}.json"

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
            return sum(1 for line in path.read_text(encoding="utf-8").split("\n") if line.strip())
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
        for index, line in enumerate(raw.split("\n"), start=1):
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
        updated = dict(record)
        if self._linked_job_state(store, record.get("job_id")) in ("cancelled", "cancelling"):
            updated.update(
                {
                    "status": "cancelled", "updated_at": now, "finished_at": now,
                    "error": {
                        "code": "job_cancelled",
                        "message": "Async task was cancelled before completion",
                    },
                }
            )
            self._write_event(store, task_id, {"event": "task_cancelled", "error": updated["error"]})
            self._write_record(store, updated)
            return updated
        updated.update(
            {
                "status": "aborted", "updated_at": now, "finished_at": now,
                "error": {
                    "code": "runner_exited",
                    "message": "Background async runner exited before completion",
                },
            }
        )
        self._write_event(store, task_id, {"event": "task_aborted", "error": updated["error"]})
        self._write_record(store, updated)
        return updated

    def _linked_job_state(self, store: JobStore, job_id: Any) -> Any:
        if not isinstance(job_id, str) or not job_id:
            return None
        try:
            if not store.job_file(job_id).is_file():
                return None
        except RelayError:
            return None
        with contextlib.suppress(RelayError):
            store.reconcile_job(job_id, grace_seconds=2.0)
        try:
            return store.load_job(job_id).get("state")
        except (RelayError, OSError, ValueError):
            return None

    def _task_runner_alive(self, record: dict[str, Any]) -> bool:
        pid = record.get("runner_pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not pid_alive(pid):
            return False
        recorded_born = record.get("runner_born")
        current_born = get_process_born(pid)
        return recorded_born is None or current_born is None or same_born(recorded_born, current_born)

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
