"""Structured flow events and atomic checkpoint persistence."""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable, TextIO

from .core import RelayError, utc_now
from .store import JOB_ID_RE, _atomic_write_json, _retry_sharing_violation

_ANSI_FINAL_EVENTS = frozenset({"flow_completed", "step_failed"})


def should_use_ansi(stream: TextIO | None) -> bool:
    if stream is None or os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    return bool(getattr(stream, "isatty", lambda: False)())


class EventEmitter:
    """Serialize callbacks and compact NDJSON or ANSI progress output."""

    def __init__(
        self,
        *,
        stream: TextIO | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        ansi_progress: bool = False,
    ):
        self.stream = stream
        self.on_event = on_event
        self.ansi_progress = ansi_progress
        self._lock = threading.Lock()

    def emit(self, event_type: str, **fields: Any) -> dict[str, Any]:
        event = {"ts": utc_now(), "event": event_type, **fields}
        with self._lock:
            if self.on_event is not None:
                self.on_event(event)
            if self.stream is not None:
                if self.ansi_progress and should_use_ansi(self.stream):
                    self._write_ansi(event)
                else:
                    self.stream.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
                self.stream.flush()
        return event

    def _write_ansi(self, event: dict[str, Any]) -> None:
        assert self.stream is not None
        stage = f" {event['stage']}" if event.get("stage") else ""
        ending = "\n" if event["event"] in _ANSI_FINAL_EVENTS else ""
        self.stream.write(f"\r\x1b[2K[relaypass] {event['event']}{stage}{ending}")


def validate_flow_id(flow_id: str) -> str:
    if not JOB_ID_RE.fullmatch(flow_id):
        raise RelayError("invalid_flow_id", f"Invalid flow_id {flow_id!r}; use [A-Za-z0-9._-]")
    return flow_id


def make_flow_id() -> str:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    return f"flow-{stamp}-{secrets.token_hex(6)}"


def _checkpoint_path(state_dir: Path, flow_id: str) -> Path:
    return state_dir / "flows" / validate_flow_id(flow_id) / "flow.json"


def load_flow_checkpoint(state_dir: Path, flow_id: str) -> dict[str, Any]:
    path = _checkpoint_path(state_dir, flow_id)
    try:
        data = json.loads(_retry_sharing_violation(lambda: path.read_text(encoding="utf-8")))
        if not isinstance(data, dict) or not isinstance(data.get("completed_stages"), dict):
            raise ValueError("invalid checkpoint schema")
        if not all(isinstance(value, dict) for value in data["completed_stages"].values()):
            raise ValueError("invalid completed stage")
        return data
    except (OSError, ValueError) as exc:
        raise RelayError("flow_not_found", f"Flow {flow_id!r} checkpoint not found or corrupt at {path}") from exc


def save_flow_checkpoint(state_dir: Path, checkpoint: dict[str, Any]) -> None:
    flow_id = validate_flow_id(str(checkpoint.get("flow_id") or ""))
    _atomic_write_json(_checkpoint_path(state_dir, flow_id), checkpoint)
