"""Shared helpers for stream-JSON CLI adapters."""

from __future__ import annotations

import json
import re
from collections.abc import Collection
from typing import Any

from ..core import RelayError
from .base import is_real_number, resolve_resumable_sid, validate_session_id

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def read_jsonl(text: str) -> tuple[list[dict[str, Any]], int, int]:
    events: list[dict[str, Any]] = []
    malformed = non_dict = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            malformed += 1
            continue
        if not isinstance(value, dict):
            non_dict += 1
            continue
        events.append(value)
    return events, malformed, non_dict


def numeric_values(raw: Any) -> dict[str, int | float]:
    return {key: value for key, value in as_dict(raw).items() if is_real_number(value)}


def text_of(content: Any) -> str | None:
    if isinstance(content, str):
        return content or None
    if isinstance(content, dict):
        return text_of(content.get("text")) or text_of(content.get("content"))
    if isinstance(content, list):
        return "".join(text_of(block) or "" for block in content) or None
    return None


def text_content(content: Any) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block["text"] for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
    return None


def merge_text(streamed: str, final: str) -> str:
    if not streamed.strip():
        return final
    if not final.strip():
        return streamed
    left, right = " ".join(streamed.split()), " ".join(final.split())
    if left in right:
        return final
    if right in left:
        return streamed
    return streamed + "\n" + final


def assemble_text(chunks: list[tuple[str, bool]], final_text: str | None) -> str:
    if final_text is not None:
        return final_text
    output = ""
    delta_run = ""
    for text, is_delta in chunks:
        if is_delta:
            output += text
            delta_run += text
            continue
        if delta_run and (text == delta_run or delta_run.endswith(text)):
            delta_run = ""
            continue
        if delta_run and text.startswith(delta_run):
            output = output[:-len(delta_run)] + text
        else:
            output += ("\n" if output and not output.endswith("\n") else "") + text
        delta_run = ""
    return output


def stream_error(ev: dict[str, Any], ev_type: str, *, subtype_error: bool = False) -> str | None:
    err = ev.get("error")
    subtype = str(ev.get("subtype") or "").lower()
    failed = (
        ev_type == "error"
        or (subtype_error and subtype == "error")
        or ev.get("is_error") is True
        or ev.get("isError") is True
        or err not in (None, "", False)
    )
    if not failed:
        return None
    if isinstance(err, dict):
        err = err.get("message") or err.get("detail") or (json.dumps(err, ensure_ascii=False) if err else None)
    if err:
        return str(err)
    for candidate in (ev.get("message"), ev.get("result"), ev.get("text")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return json.dumps(ev, ensure_ascii=False)[:400]


def stream_event_text(ev: dict[str, Any], ev_type: str, terminal_types: Collection[str]) -> tuple[str | None, str | None, str | None]:
    nested = as_dict(ev.get("message"))
    role = str(ev.get("role") or nested.get("role") or "").lower()
    if role in ("user", "tool", "system"):
        return None, None, None
    delta = text_of(ev.get("delta"))
    if delta is None and "delta" in ev_type:
        delta = text_of(ev.get("text")) or text_of(ev.get("content"))
    if delta:
        return delta, None, None
    if ev_type in terminal_types:
        for key in ("result", "final", "text", "content"):
            final = text_of(ev.get(key))
            if final:
                return None, None, final
    if ev_type in ("message", "assistant") or "assistant" in ev_type or "message" in ev_type:
        message = text_of(ev.get("message")) or text_of(ev.get("content")) or text_of(ev.get("text"))
        if message:
            return None, message, None
    return None, None, None


def parse_stream(
    stdout_text: str,
    *,
    session_keys: Collection[str],
    terminal_types: Collection[str],
    init_event_types: Collection[str],
    nested_session: bool,
    subtype_error: bool = False,
    include_duration: bool = False,
) -> dict[str, Any]:
    session_id: str | None = None
    deltas: list[str] = []
    messages: list[str] = []
    final_text = ""
    errors: list[str] = []
    usage: dict[str, int | float] = {}
    cost_usd: float | None = None
    duration_ms: float | None = None
    num_turns: int | None = None
    initialized = False
    events, malformed, non_dict = read_jsonl(stdout_text)
    for ev in events:
        ev_type = str(ev.get("type") or "").lower()
        candidates = [ev.get(key) for key in session_keys]
        if nested_session:
            candidates.append(as_dict(ev.get("session")).get("id"))
        for value in candidates:
            if isinstance(value, str) and value.strip():
                session_id = value.strip()
                break
        initialized = initialized or ev_type in init_event_types
        error = stream_error(ev, ev_type, subtype_error=subtype_error)
        if error:
            errors.append(error)
        delta, message, final = stream_event_text(ev, ev_type, terminal_types)
        if delta:
            deltas.append(delta)
        if message:
            messages.append(message)
        if final:
            final_text = final
        for key in ("cost_usd", "total_cost_usd", "cost"):
            value = ev.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                cost_usd = float(value)
        value = ev.get("duration_ms")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            duration_ms = float(value)
        value = ev.get("num_turns")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            num_turns = int(value)
        numeric = numeric_values(ev.get("usage"))
        if numeric:
            usage = numeric
    result: dict[str, Any] = {
        "session_id": session_id,
        "response_text": merge_text(merge_text("".join(deltas), "\n".join(messages)), final_text),
        "errors": errors,
        "initialized": initialized,
        "malformed_lines": malformed + non_dict,
        "usage": usage,
        "cost_usd": cost_usd,
        "num_turns": num_turns,
    }
    return {**result, **({"duration_ms": duration_ms} if include_duration else {})}


def validate_model(model: str | None, backend: str) -> str:
    candidate = model.strip() if isinstance(model, str) else model
    if candidate is None or candidate == "default":
        return "default"
    if not isinstance(candidate, str) or not candidate or candidate.startswith("-") or _CONTROL_CHARS_RE.search(candidate):
        raise RelayError(f"{backend}_invalid_model", f"Invalid model {model!r} for --backend {backend}")
    return candidate


def validate_resume(resume_session_id: str | None, backend: str, label: str) -> str | None:
    if resume_session_id is None:
        return None
    valid = validate_session_id(resume_session_id)
    if valid is None:
        raise RelayError(
            f"{backend}_invalid_session_id",
            f"Invalid {label} resume session ID: {resume_session_id!r}",
            details={"native_session_id": None, "resumable": False},
        )
    return valid


def settle_session(
    raw_sid: str | None, resume_session_id: str | None, initialized: bool, backend: str, label: str
) -> tuple[str | None, list[str]]:
    valid_sid = resolve_resumable_sid(raw_sid, initialized=initialized, resume_session_id=resume_session_id)
    if raw_sid and initialized:
        if validate_session_id(raw_sid) is None:
            raise RelayError(
                f"{backend}_invalid_session_id",
                f"{label} returned an invalid session ID: {raw_sid!r}",
                details={"native_session_id": None, "resumable": False},
            )
        if resume_session_id is not None and valid_sid != resume_session_id:
            raise RelayError(
                f"{backend}_session_mismatch",
                f"Expected resumed session {resume_session_id}, got {raw_sid}",
                details={"native_session_id": None, "resumable": False},
            )
    sid = valid_sid or (resume_session_id if initialized and not raw_sid else None)
    warnings = [] if sid else [f"{label} JSONL output did not contain a session_id; resume unavailable."]
    return sid, warnings
