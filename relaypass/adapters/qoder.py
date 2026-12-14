"""Cross-platform Qoder CLI backend with session resume and transcript verification."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from ..core import RelayError, RoundResult
from ..process import RunOutput, run_cli
from ._stream import as_dict
from .base import (
    BackendAdapter,
    is_real_number,
    resolve_resumable_sid,
    scrub_env,
    validate_session_id,
)

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)

# Observed internal model keys recorded by qodercli 1.1.103 in modelUsage & transcript runtime-config.
NATIVE_MODEL_KEYS: dict[str, str] = {
    "GLM-5.4": "gmodel_latest",
    "DeepSeek-Flash": "dfmodel",
    "Kimi-K3.1-Pro": "kmodel_latest",
    "Qwen4-Max": "qmodel_latest",
    "Step-5": "jmodel",
    "GLM-5.3-Flash": "gfmodel",
}

# Opaque tiers / undisclosed black-box built-in models refused unless --allow-opaque is explicitly set.
OPAQUE_MODELS = frozenset({"Auto", "Ultimate", "Fast", "Efficient", "Sonus", "Cantus"})

# Built-in MCP proxy tools offered by qodercli 1.1.103 even under restricted --tools.
DENIED_MCP_PROXY_TOOLS = ("mcp_call", "mcp_get", "mcp_list")

ROLE_TOOLS: dict[str, tuple[list[str], list[str]]] = {
    # (allowed_tools, disallowed_tools)
    "worker": (
        ["Read", "Glob", "Grep", "Edit", "Write", "Bash"],
        list(DENIED_MCP_PROXY_TOOLS),
    ),
    "reviewer": (
        ["Read", "Glob", "Grep", "Bash"],
        ["Edit", "Write", *DENIED_MCP_PROXY_TOOLS],
    ),
    "readonly": (
        ["Read", "Glob", "Grep"],
        ["Edit", "Write", "Bash", *DENIED_MCP_PROXY_TOOLS],
    ),
}

RUN_SETTINGS = {
    "general": {"enableAutoUpdate": False},
    "aiCodeStatistics": {"enabled": False},
}

STRIP_ENV_VARS = frozenset({
    "QODER_SESSION_ID",
    "QODER_MODEL",
    "QODER_PERMISSION_MODE",
    "QODER_WORKING_DIR",
})

REQUIRED_FLAGS = (
    "print",
    "output-format",
    "model",
    "reasoning-effort",
    "permission-mode",
    "tools",
    "allowed-tools",
    "disallowed-tools",
    "resume",
    "setting-sources",
    "strict-mcp-config",
    "settings",
    "cwd",
)


def _qoder_home() -> Path:
    return Path(os.environ.get("QODER_CONFIG_DIR") or (Path.home() / ".qoder")).expanduser().resolve()


def _resolve_binary(explicit: str | None = None) -> str:
    cand = explicit or shutil.which("qodercli")
    if not cand:
        raise RelayError("qoder_missing", "qodercli not found on PATH; pass --binary or add qodercli to PATH")
    return str(Path(cand).resolve())


def _clean_env() -> dict[str, str]:
    return scrub_env(names=STRIP_ENV_VARS)


def _quick_call(binary: str, *args: str) -> str:
    try:
        r = subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=_clean_env(),
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RelayError("qoder_probe_failed", f"qodercli {' '.join(args)} failed: {exc}") from exc
    if r.returncode != 0:
        raise RelayError("qoder_probe_failed", f"qodercli {' '.join(args)} exited {r.returncode}: {r.stderr[:240]}")
    return ANSI_RE.sub("", r.stdout or "").strip()


def _parse_listed_models(text: str) -> list[str]:
    out = []
    for ln in text.splitlines():
        s = ln.strip()
        if s and s != "MODEL":
            out.append(s)
    return out


def _find_transcript(session_id: str, settle_s: float = 2.0) -> Path | None:
    proj = _qoder_home() / "projects"
    if not proj.is_dir():
        return None
    deadline = time.monotonic() + settle_s
    while True:
        matches = list(proj.rglob(f"{session_id}.jsonl"))
        if matches:
            return matches[0]
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.2)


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


class QoderAdapter(BackendAdapter):
    name = "qoder"
    supports_resume = True
    supports_reviewer_resume = True

    def probe(self, *, binary: str | None = None) -> dict[str, Any]:
        try:
            exe = _resolve_binary(binary)
        except RelayError as exc:
            return {"backend": self.name, "available": False, "error": exc.message}
        try:
            with ThreadPoolExecutor(max_workers=3) as pool:
                # Results are consumed in the original sequential order so failures report deterministically.
                version, help_txt, models_txt = pool.map(
                    lambda arg: _quick_call(exe, arg), ("--version", "--help", "--list-models")
                )
            missing = sorted(set(REQUIRED_FLAGS) - set(re.findall(r"(?<![\w-])--([a-z][a-z0-9-]*)\b", help_txt)))
            models = _parse_listed_models(models_txt)
        except RelayError as exc:
            return {"backend": self.name, "available": False, "binary": exe, "error": exc.message}
        return {
            "backend": self.name,
            "available": not missing,
            "binary": exe,
            "version": version,
            "supports_resume": True,
            "missing_flags": missing,
            "models": models,
        }

    def resolve_model(
        self,
        model: str | None,
        effort: str | None,
        *,
        role: str,
        allow_opaque: bool = False,
        binary: str | None = None,
    ) -> tuple[str, str | None]:
        if not model:
            if allow_opaque:
                return "default", effort
            raise RelayError(
                "qoder_model_required",
                "Specify --model for --backend qoder (run `relaypass probe --backend qoder` "
                "to list concrete models, or pass --allow-opaque).",
            )
        if model in OPAQUE_MODELS and not allow_opaque:
            raise RelayError(
                "qoder_opaque_model",
                f"Model {model!r} is an opaque tier; pick an explicit model from "
                "`relaypass probe --backend qoder` or pass --allow-opaque.",
            )
        exe = _resolve_binary(binary)
        listed = _parse_listed_models(_quick_call(exe, "--list-models"))
        if model not in listed:
            raise RelayError(
                "qoder_model_unavailable",
                f"Model {model!r} is not listed by this Qoder account (available: {', '.join(listed)})",
            )
        return model, effort

    def build_argv(
        self,
        *,
        binary: str,
        cwd: Path,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
        extra_tools: list[str] | None = None,
        max_output_tokens: int | None = None,
        max_model_request_retries: int | None = None,
        context_window: int | None = None,
    ) -> list[str]:
        if context_window is not None:
            _validate_positive_int(context_window, "context_window")
        if resume_session_id:
            valid_resume = validate_session_id(resume_session_id, pattern=UUID_RE)
            if valid_resume is None:
                raise RelayError(
                    "qoder_session_invalid",
                    f"Invalid Qoder resume session ID: {resume_session_id!r}",
                    details={"native_session_id": None, "resumable": False},
                )
            resume_session_id = valid_resume
        allow_t, deny_t = ROLE_TOOLS.get(role, ROLE_TOOLS["readonly"])
        allow_list = list(extra_tools) if extra_tools else list(allow_t)
        argv = [
            binary,
            "--print",
            "--output-format",
            "stream-json",
        ]
        if model and model != "default":
            argv += ["--model", model]
        if effort:
            argv += ["--reasoning-effort", effort]
        argv += [
            "--permission-mode",
            "dont_ask",
            "--tools",
            ",".join(allow_list),
            "--allowed-tools",
            ",".join(allow_list),
            "--disallowed-tools",
            ",".join(deny_t),
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--settings",
            json.dumps(RUN_SETTINGS, separators=(",", ":")),
            "--cwd",
            str(cwd.resolve()),
        ]
        if resume_session_id:
            argv += ["--resume", resume_session_id]
        if max_output_tokens is not None:
            argv += ["--max-output-tokens", str(max_output_tokens)]
        if max_model_request_retries is not None:
            argv += ["--max-model-request-retries", str(max_model_request_retries)]
        if context_window is not None:
            argv += ["--context-window", str(context_window)]
        return argv

    def run_round(
        self,
        *,
        prompt: str,
        cwd: Path,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
        round_dir: Path,
        timeout: int,
        binary: str | None = None,
        extra_tools: list[str] | None = None,
        max_output_tokens: int | None = None,
        max_model_request_retries: int | None = None,
        max_turns: int | None = None,
        context_window: int | None = None,
    ) -> RoundResult:
        if max_turns is not None:
            _validate_positive_int(max_turns, "max_turns")
        if context_window is not None:
            _validate_positive_int(context_window, "context_window")
        exe = _resolve_binary(binary)
        argv = self.build_argv(
            binary=exe, cwd=cwd, role=role, model=model, effort=effort,
            resume_session_id=resume_session_id, extra_tools=extra_tools,
            max_output_tokens=max_output_tokens, max_model_request_retries=max_model_request_retries,
            context_window=context_window,
        )
        out = run_cli(
            argv, cwd=cwd, stdin_text=prompt, env=_clean_env(), timeout=timeout,
            stdout_path=round_dir / "stdout.jsonl", stderr_path=round_dir / "stderr.log",
            line_stop_predicate=_turn_limit_predicate(max_turns) if max_turns is not None else None,
        )
        parsed = parse_stream_json(out.stdout)
        _raise_round_error(out, parsed, resume_session_id, timeout, max_turns)
        warnings: list[str] = []
        raw_sid = parsed["session_id"]
        valid_sid = validate_session_id(raw_sid, pattern=UUID_RE)
        if resume_session_id and raw_sid not in (None, "") and raw_sid != resume_session_id:
            raise RelayError(
                "qoder_session_mismatch",
                f"Expected resumed session {resume_session_id}, got {raw_sid!r}",
                details={"native_session_id": None, "resumable": False},
            )
        sid = valid_sid or resume_session_id
        if (raw_sid and valid_sid is None) or not sid:
            warnings.append(f"Unexpected or missing Qoder session_id: {raw_sid!r}")

        _, deny_t = ROLE_TOOLS.get(role, ROLE_TOOLS["readonly"])
        leaked = sorted(set(parsed["offered_tools"]) & set(deny_t))
        if leaked:
            raise RelayError(
                "qoder_tool_leak",
                f"Disallowed tools offered by qodercli in role={role}: {leaked}",
                details={"native_session_id": sid, "resumable": bool(sid)},
            )
        if deny_t and not parsed["offered_tools"]:
            warnings.append("Qoder init event omitted tools list; could not verify disallowed proxy tools")

        transcript_path: str | None = None
        verified_effort: str | None = None
        verified_cw_found = False
        verified_cw: int | None = None
        native_keys = list(parsed["model_usage_keys"])
        if sid and UUID_RE.fullmatch(sid):
            tp = _find_transcript(sid)
            if tp is not None:
                transcript_path = str(tp)
                t_model, verified_effort, verified_cw_found, verified_cw = _read_transcript_meta(tp)
                if t_model and t_model not in native_keys:
                    native_keys.append(t_model)
                if effort and verified_effort is None:
                    warnings.append(f"Requested reasoning_effort={effort!r}, but Qoder transcript recorded reasoningEffort=null")
                elif effort and verified_effort != effort:
                    warnings.append(f"Requested reasoning_effort={effort!r}, Qoder transcript recorded {verified_effort!r}")
                if context_window is not None and verified_cw_found and verified_cw != context_window:
                    warnings.append(f"Requested context_window={context_window}, but Qoder transcript recorded contextWindow={verified_cw!r}")

        expected_key = NATIVE_MODEL_KEYS.get(model)
        if expected_key and native_keys and expected_key not in native_keys:
            warnings.append(f"Model {model!r} mapped to unexpected native key(s) {native_keys} (expected {expected_key!r})")
        if parsed["permission_denials"]:
            warnings.append(f"qodercli denied {len(parsed['permission_denials'])} tool call(s) under dont_ask permission mode")

        raw_meta: dict[str, Any] = {
            "init_model": parsed["init_model"], "permission_mode": parsed["permission_mode"],
            "offered_tools": parsed["offered_tools"], "permission_denials": parsed["permission_denials"],
            "duration_api_ms": parsed["duration_api_ms"],
        }
        if context_window is not None:
            raw_meta["requested_context_window"] = context_window
            if verified_cw_found:
                raw_meta["verified_context_window"] = verified_cw
        return RoundResult(
            backend=self.name, model=model, effort=effort, role=role, native_session_id=sid,
            response_text=parsed["response_text"], exit_code=out.exit_code, duration_ms=out.duration_ms,
            credits=parsed["credits"], cost_usd=parsed["cost_usd"], num_turns=parsed["num_turns"],
            native_model_keys=native_keys, verified_effort=verified_effort,
            transcript_path=transcript_path, warnings=warnings, raw_meta=raw_meta,
        )
