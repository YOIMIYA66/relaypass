"""Antigravity model and conversation parsing and result validation."""

from __future__ import annotations

import json
import re
from typing import Any

from ..core import RelayError
from ..process import RunOutput
from ._stream import as_dict, read_jsonl
from .base import is_real_number, validate_session_id

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

USAGE_FIELDS: tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_tokens",
    "total_tokens",
)

SUCCESS_STATUS = "SUCCESS"
FAILURE_STATUSES = frozenset({
    "ERROR",
    "CANCELED",
    "INTERRUPTED",
    "INVALID",
    "WAITING",
    "RUNNING",
})

_JSON_ENVELOPE_KEYS = frozenset({
    "conversation_id",
    "status",
    "response",
    "error",
    "duration_seconds",
    "num_turns",
    "usage",
})


def _parse_models_tsv(stdout_text: str) -> tuple[list[str], dict[str, str]]:
    """Parse `agy models` TSV stdout (`<slug>\\t<Display Name>`) into (slugs, slug->label map)."""
    cleaned = ANSI_RE.sub("", stdout_text or "")
    slugs: list[str] = []
    seen: set[str] = set()
    labels: dict[str, str] = {}

    for raw in cleaned.splitlines():
        line = raw.strip()
        if not line:
            continue
        if "\t" in raw:
            left, right = raw.split("\t", 1)
            slug = left.strip()
            label = right.strip()
        else:
            parts = re.split(r"\s{2,}", line, maxsplit=1)
            slug = parts[0].strip()
            label = parts[1].strip() if len(parts) > 1 else ""
        if not slug or any(ch.isspace() for ch in slug):
            continue
        if slug.upper() in ("MODEL", "SLUG", "ID") and label.upper() in ("", "NAME", "DISPLAY NAME", "LABEL"):
            continue
        if slug in seen:
            continue
        seen.add(slug)
        slugs.append(slug)
        if label:
            labels[slug] = label
    return slugs, labels


def _valid_conversation_id(raw: Any) -> str | None:
    return validate_session_id(raw, pattern=CONVERSATION_ID_RE)


def _non_bool_float(value: Any) -> float | None:
    return float(value) if is_real_number(value) else None


def _non_bool_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _extract_usage(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for key in USAGE_FIELDS:
        val = _non_bool_int(raw.get(key))
        if val is not None:
            out[key] = val
    return out


def _normalize_text_field(raw: Any) -> str | None:
    if isinstance(raw, str):
        s = raw.strip()
        return s or None
    if raw is None or raw == "":
        return None
    return str(raw)


def _extract_raw_id(raw: Any) -> str | None:
    if isinstance(raw, str):
        s = raw.strip()
        return s or None
    return None


def encode_stream_user_message(prompt: str) -> str:
    """Encode a single prompt as an `agy --input-format stream-json` NDJSON user event line."""
    return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"


def _format_result(
    format_name: str,
    init_events: list[dict[str, Any]],
    result_events: list[dict[str, Any]],
    *,
    conversation_id: str | None = None,
    step_count: int = 0,
    text_deltas: list[str] | None = None,
) -> dict[str, Any]:
    init = init_events[-1] if init_events else {}
    res = result_events[-1] if result_events else {}
    res_cid = _extract_raw_id(res.get("conversation_id")) or conversation_id
    status = _normalize_text_field(res.get("status"))
    error = _normalize_text_field(res.get("error"))
    finished_reason = _normalize_text_field(res.get("finished_reason"))
    response_text = res["response"] if isinstance(res.get("response"), str) else "".join(text_deltas or [])
    raw_tools = init.get("tools")
    offered_tools = [t for t in raw_tools if isinstance(t, str)] if isinstance(raw_tools, list) else []
    return {
        "format": format_name,
        "init_count": len(init_events),
        "step_count": step_count,
        "result_count": len(result_events),
        "conversation_id": res_cid,
        "session_id": res_cid,
        "status": status,
        "response_text": response_text,
        "error": error,
        "finished_reason": finished_reason,
        "duration_seconds": _non_bool_float(res.get("duration_seconds")),
        "num_turns": _non_bool_int(res.get("num_turns")),
        "usage": _extract_usage(res.get("usage")),
        "init_model": _normalize_text_field(init.get("model")),
        "init_cwd": _normalize_text_field(init.get("cwd")),
        "permission_mode": _normalize_text_field(init.get("permission_mode")),
        "offered_tools": offered_tools,
        "is_error": not result_events or status != SUCCESS_STATUS or bool(error) or bool(finished_reason),
    }


def parse_agy_output(stdout_text: str) -> dict[str, Any]:
    """Parse `agy` `--output-format json` (single object) or `--output-format stream-json` (NDJSON)."""
    text = (stdout_text or "").strip()
    if not text:
        return _format_result("empty", [], [])
    try:
        obj = json.loads(text)
    except ValueError:
        obj = None
    if isinstance(obj, dict) and "event" not in obj and (_JSON_ENVELOPE_KEYS & obj.keys()):
        return _format_result("json", [], [obj])

    init_events: list[dict[str, Any]] = []
    result_events: list[dict[str, Any]] = []
    step_count = 0
    conversation_id: str | None = None
    text_deltas: list[str] = []
    saw_event = False
    events, _, _ = read_jsonl(text)
    for ev in events:
        top_cid = _extract_raw_id(ev.get("conversation_id"))
        if top_cid:
            conversation_id = top_cid
        ev_name = ev.get("event")
        if ev_name not in ("init", "step_update", "result"):
            continue
        saw_event = True
        payload = as_dict(ev.get(ev_name))
        if ev_name == "result" and not isinstance(ev.get("result"), dict):
            payload = ev
        inner_cid = _extract_raw_id(payload.get("conversation_id"))
        if inner_cid:
            conversation_id = inner_cid
        if ev_name == "init":
            init_events.append(payload)
        elif ev_name == "step_update":
            step_count += 1
            if payload.get("step_type") == "agent_response" and isinstance(payload.get("text_delta"), str):
                text_deltas.append(payload["text_delta"])
        else:
            result_events.append(payload)
    return _format_result(
        "stream-json" if saw_event else "unknown",
        init_events,
        result_events,
        conversation_id=conversation_id,
        step_count=step_count,
        text_deltas=text_deltas,
    )


def _raise_round_error(
    out: RunOutput, parsed: dict[str, Any], resumable_sid: str | None, timeout: int
) -> None:
    if out.timed_out:
        raise RelayError(
            "agy_timeout",
            f"agy timed out after {timeout}s",
            details={"native_session_id": resumable_sid, "resumable": bool(resumable_sid)},
        )
    if parsed["finished_reason"] == "print_timeout":
        detail = (parsed["error"] or out.stderr or "").strip()[:300]
        suffix = f": {detail}" if detail else ""
        raise RelayError(
            "agy_timeout",
            f"agy hit --print-timeout after {timeout}s{suffix}",
            details={
                "exit_code": out.exit_code,
                "parsed": parsed,
                "native_session_id": resumable_sid,
                "resumable": bool(resumable_sid),
            },
        )
    if out.exit_code == 0 and not parsed["is_error"]:
        return
    details = {
        "exit_code": out.exit_code,
        "parsed": parsed,
        "native_session_id": resumable_sid,
        "resumable": bool(resumable_sid),
    }
    error_detail = (parsed["error"] or out.stderr or parsed["response_text"] or "").strip()
    if out.exit_code != 0:
        raise RelayError(
            "agy_nonzero_exit",
            f"agy exited {out.exit_code}: {error_detail[:400]}",
            details=details,
        )
    reason_bits = [f"status={parsed['status']!r}"]
    if parsed["finished_reason"]:
        reason_bits.append(f"finished_reason={parsed['finished_reason']!r}")
    suffix = f": {error_detail[:400]}" if error_detail else ""
    raise RelayError(
        "agy_result_invalid",
        f"agy did not emit a clean SUCCESS result ({', '.join(reason_bits)}){suffix}",
        details=details,
    )
