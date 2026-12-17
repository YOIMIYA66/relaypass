"""Qoder transcript parsing, telemetry and result validation."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from ..core import RelayError
from ..process import RunOutput
from ._stream import as_dict
from .base import is_real_number, resolve_resumable_sid

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def _parse_listed_models(text: str) -> list[str]:
    out = []
    for ln in text.splitlines():
        s = ln.strip()
        if s and s != "MODEL":
            out.append(s)
    return out


def _read_transcript_meta(path: Path) -> tuple[str | None, str | None, bool, int | None]:
    """Read last runtime-config (native_model, reasoningEffort, has_cw, contextWindow) from transcript."""
    native_model: str | None = None
    effort: str | None = None
    has_cw = False
    cw: int | None = None
    try:
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("type") == "runtime-config":
                if ev.get("model"):
                    native_model = str(ev["model"])
                if "reasoningEffort" in ev:
                    effort = ev["reasoningEffort"]
                if "contextWindow" in ev:
                    has_cw = True
                    raw_cw = ev.get("contextWindow")
                    cw = raw_cw if (isinstance(raw_cw, int) and not isinstance(raw_cw, bool)) else None
    except OSError:
        pass
    return native_model, effort, has_cw, cw


def parse_stream_json(stdout_text: str) -> dict[str, Any]:
    """Parse qodercli --output-format stream-json output into structured metadata + text."""
    init_events: list[dict[str, Any]] = []
    result_events: list[dict[str, Any]] = []
    assistant_chunks: list[str] = []
    assistant_turns = 0
    seen_assistant_ids: set[str] = set()
    tool_calls = 0
    last_tool: str | None = None

    for raw in stdout_text.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("type")
        subtype = ev.get("subtype")
        if ev_type == "system" and subtype == "init":
            init_events.append(ev)
        elif ev_type == "result":
            result_events.append(ev)
        elif ev_type == "assistant":
            msg = ev.get("message")
            msg_id = _assistant_message_id(ev)
            if msg_id is None:
                assistant_turns += 1
            elif msg_id not in seen_assistant_ids:
                seen_assistant_ids.add(msg_id)
                assistant_turns += 1
            if isinstance(msg, dict):
                content = msg.get("content")
                if isinstance(content, list):
                    for blk in content:
                        if not isinstance(blk, dict):
                            continue
                        if blk.get("type") == "text" and isinstance(blk.get("text"), str):
                            assistant_chunks.append(blk["text"])
                        elif blk.get("type") == "tool_use":
                            tool_calls += 1
                            name = blk.get("name")
                            if isinstance(name, str) and name:
                                last_tool = name
                elif isinstance(content, str):
                    assistant_chunks.append(content)

    init = init_events[-1] if init_events else {}
    res = result_events[-1] if result_events else {}
    text = res.get("result") if isinstance(res.get("result"), str) else "\n".join(assistant_chunks).strip()
    model_usage = as_dict(res.get("modelUsage"))
    credits_val = res.get("total_credits")
    fallback_credits = res.get("credits")
    if credits_val is None and is_real_number(fallback_credits):
        credits_val = fallback_credits
    cost_usd = res.get("total_cost_usd")
    errors = [str(x) for x in res["errors"]] if isinstance(res.get("errors"), list) else []
    credits = float(credits_val) if isinstance(credits_val, (int, float)) and not isinstance(credits_val, bool) else None
    cost = float(cost_usd) if isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool) else None
    return {
        "init_count": len(init_events),
        "result_count": len(result_events),
        "session_id": res.get("session_id") or init.get("session_id"),
        "init_model": init.get("model"),
        "permission_mode": init.get("permissionMode"),
        "offered_tools": init.get("tools") or [],
        "init_cwd": init.get("cwd"),
        "subtype": res.get("subtype"),
        "is_error": res.get("is_error"),
        "response_text": text or "",
        "model_usage_keys": sorted(model_usage.keys()),
        "credits": credits,
        "cost_usd": cost,
        "num_turns": res.get("num_turns"),
        "duration_api_ms": res.get("duration_api_ms"),
        "permission_denials": res.get("permission_denials") or [],
        "errors": errors,
        "error_code": res.get("error_code"),
        "assistant_turns": assistant_turns,
        "tool_calls": tool_calls,
        "last_tool": last_tool,
        "stdout_bytes": len(stdout_text.encode("utf-8")),
    }


def _round_session(parsed: dict[str, Any], resume_session_id: str | None) -> str | None:
    initialized = (
        parsed["init_count"] > 0
        or bool(parsed.get("num_turns"))
        or (parsed["result_count"] > 0 and parsed["is_error"] is False)
    )
    return resolve_resumable_sid(
        parsed.get("session_id"),
        initialized=initialized,
        resume_session_id=resume_session_id,
        pattern=UUID_RE,
    )


def _validate_positive_int(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise RelayError("invalid_args", f"{name} must be an int >= 1 (got {value!r})")


def _assistant_message_id(event: dict[str, Any]) -> str | None:
    msg = event.get("message")
    if isinstance(msg, dict):
        mid = msg.get("id")
        if isinstance(mid, str) and mid.strip():
            return mid.strip()
    return None


def _turn_limit_predicate(max_turns: int) -> Callable[[bytes], str | None]:
    seen = 0
    seen_ids: set[str] = set()

    def predicate(line: bytes) -> str | None:
        nonlocal seen
        if b'"assistant"' not in line:
            return None
        try:
            event = json.loads(line)
        except ValueError:
            return None
        if isinstance(event, dict) and event.get("type") == "assistant":
            msg_id = _assistant_message_id(event)
            if msg_id is None:
                seen += 1
            elif msg_id not in seen_ids:
                seen_ids.add(msg_id)
                seen += 1
            if seen > max_turns:
                return "qoder_max_turns_exceeded"
        return None

    return predicate


def _partial_telemetry(parsed: dict[str, Any]) -> dict[str, Any]:
    return {
        "assistant_turns": parsed["assistant_turns"],
        "tool_calls": parsed["tool_calls"],
        "last_tool": parsed["last_tool"],
        "stdout_bytes": parsed["stdout_bytes"],
        "permission_denials": parsed["permission_denials"],
        "init_model": parsed["init_model"],
    }


def _raise_round_error(
    out: RunOutput,
    parsed: dict[str, Any],
    resume_session_id: str | None,
    timeout: int,
    max_turns: int | None = None,
) -> None:
    if out.stopped_reason == "qoder_max_turns_exceeded":
        sid = _round_session(parsed, resume_session_id)
        raise RelayError(
            "qoder_max_turns_exceeded",
            f"qodercli exceeded max_turns={max_turns} "
            f"(assistant_turns={parsed['assistant_turns']}, tool_calls={parsed['tool_calls']}, "
            f"last_tool={parsed['last_tool'] or 'none'})",
            details={
                "native_session_id": sid,
                "resumable": bool(sid),
                "max_turns": max_turns,
                "duration_ms": out.duration_ms,
                **_partial_telemetry(parsed),
            },
        )
    if out.timed_out:
        sid = _round_session(parsed, resume_session_id)
        raise RelayError(
            "qoder_timeout",
            f"qodercli timed out after {timeout}s "
            f"(assistant_turns={parsed['assistant_turns']}, tool_calls={parsed['tool_calls']}, "
            f"last_tool={parsed['last_tool'] or 'none'})",
            details={
                "native_session_id": sid,
                "resumable": bool(sid),
                "duration_ms": out.duration_ms,
                **_partial_telemetry(parsed),
            },
        )
    if out.exit_code == 0 and parsed["result_count"] > 0 and parsed["is_error"] is False and parsed["subtype"] == "success":
        return
    sid = _round_session(parsed, resume_session_id)
    details = {
        "exit_code": out.exit_code,
        "parsed": parsed,
        "native_session_id": sid,
        "resumable": bool(sid),
    }
    upstream_errors = "; ".join(parsed["errors"][:3])
    error_detail = out.stderr or parsed["response_text"]
    if not out.stderr and upstream_errors:
        error_detail = "\n".join(x for x in (upstream_errors, error_detail) if x)
    err_text = f"{out.stderr or ''}\n{upstream_errors}\n{parsed['response_text']}".lower()
    if "max_tokens" in err_text and ("conflicting finish_reason" in err_text or "tool_use" in err_text):
        raise RelayError(
            "qoder_output_truncated",
            "qodercli hit the model output-token limit mid tool call (output truncated). "
            "Retry with a larger --max-output-tokens budget, or resume this session with smaller "
            "incremental edits via `relaypass cycle --resume-job <job_id> --message ...`.",
            details=details,
        )
    if out.exit_code != 0:
        raise RelayError(
            "qoder_nonzero_exit",
            f"qodercli exited {out.exit_code}: {error_detail[:400]}",
            details=details,
        )
    invalid_detail = f": {error_detail[:400]}" if not out.stderr and upstream_errors else ""
    raise RelayError(
        "qoder_result_invalid",
        f"qodercli did not emit a clean success result (subtype={parsed['subtype']!r}, is_error={parsed['is_error']!r}){invalid_detail}",
        details=details,
    )
