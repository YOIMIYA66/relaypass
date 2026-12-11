"""Google Gemini CLI (`gemini --output-format stream-json`) headless backend adapter."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..core import RelayError, RoundResult
from ..process import run_cli
from .base import (
    BackendAdapter,
    is_real_number,
    resolve_resumable_sid,
    scrub_env,
    validate_session_id,
)

ROLES = frozenset({"worker", "reviewer", "readonly"})
STRIP_ENV_VARS = frozenset({"GEMINI_SESSION_ID", "GEMINI_CLI_SESSION_ID"})
REQUIRED_FLAGS = ("output-format", "approval-mode", "resume", "model")
INIT_EVENT_TYPES = frozenset({"init", "message", "assistant", "tool_use", "tool_result", "result"})


def _resolve_binary(explicit: str | None = None) -> str:
    candidate = explicit or shutil.which("gemini")
    if not candidate:
        raise RelayError("gemini_missing", "gemini CLI not found on PATH; pass --binary or add gemini to PATH")
    return str(Path(candidate).resolve())


def _validate_inputs(role: str, model: str | None, effort: str | None) -> str:
    if role not in ROLES:
        raise RelayError("gemini_invalid_role", f"Unknown Gemini role: {role!r}")
    if effort is not None:
        raise RelayError(
            "gemini_unsupported_effort",
            "Gemini has no verified cross-version reasoning-effort flag; effort must be omitted.",
        )
    if model is None:
        return "default"
    if not isinstance(model, str):
        raise RelayError("gemini_invalid_model", f"Invalid Gemini model: {model!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in model):
        raise RelayError("gemini_invalid_model", f"Invalid Gemini model: {model!r}")
    normalized = model.strip()
    if normalized == "default":
        return "default"
    if not normalized or normalized.startswith("-"):
        raise RelayError("gemini_invalid_model", f"Invalid Gemini model: {model!r}")
    return normalized


def _validate_resume(resume_session_id: str | None) -> str | None:
    if resume_session_id is None:
        return None
    valid = validate_session_id(resume_session_id)
    if valid is None:
        raise RelayError(
            "gemini_invalid_session_id",
            f"Invalid Gemini resume session ID: {resume_session_id!r}",
            details={"native_session_id": None, "resumable": False},
        )
    return valid


def _clean_env() -> dict[str, str]:
    return scrub_env(names=STRIP_ENV_VARS)


def _text_content(content: Any) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block["text"] for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
    return None


def _event_text(event: dict[str, Any]) -> tuple[str | None, bool]:
    event_type = event.get("type")
    if event_type == "message":
        if event.get("role") != "assistant":
            return None, False
        delta = event.get("delta")
        if isinstance(delta, dict):
            return _text_content(delta.get("content") or delta.get("text")), True
        if isinstance(delta, str):
            return delta, True
        return _text_content(event.get("content")), delta is True
    if event_type == "assistant":
        return _text_content(event.get("content") or event.get("text")), event.get("delta") is True
    if event_type == "result":
        for key in ("result", "response", "text", "content"):
            text = _text_content(event.get(key))
            if text:
                return text, False
    return None, False


def _assemble_text(chunks: list[tuple[str, bool]], final_text: str | None) -> str:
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


def _numeric_values(raw: Any) -> dict[str, int | float]:
    if not isinstance(raw, dict):
        return {}
    return {key: value for key, value in raw.items() if is_real_number(value)}


def _result_stats(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("stats") if isinstance(event.get("stats"), dict) else {}
    stats = _numeric_values(raw)
    if isinstance(raw.get("models"), dict):
        stats["models"] = {name: _numeric_values(values) for name, values in raw["models"].items()}
    if isinstance(raw.get("usage"), dict):
        stats["usage"] = _numeric_values(raw["usage"])
    return stats


def _error_message(event: dict[str, Any]) -> str | None:
    if event.get("type") != "error" and not (
        event.get("type") == "result" and str(event.get("status") or "").lower() == "error"
    ):
        return None
    raw = event.get("error")
    if isinstance(raw, dict):
        return str(raw.get("message") or raw)
    return str(raw or event.get("message") or event.get("response") or "Gemini reported an error")


def parse_gemini_jsonl(stdout_text: str) -> dict[str, Any]:
    session_id: Any = None
    session_ids: list[Any] = []
    initialized = False
    init_model: str | None = None
    chunks: list[tuple[str, bool]] = []
    final_text: str | None = None
    errors: list[str] = []
    warnings: list[str] = []
    tool_events: list[dict[str, Any]] = []
    stats: dict[str, Any] = {}
    status: str | None = None
    malformed = 0
    for raw in (stdout_text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            malformed += 1
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        initialized = initialized or event_type in INIT_EVENT_TYPES
        raw_sid = event.get("session_id") if event.get("session_id") not in (None, "") else event.get("sessionId")
        if raw_sid not in (None, ""):
            session_id = raw_sid
            session_ids.append(raw_sid)
        if event_type == "init" and isinstance(event.get("model"), str):
            init_model = event["model"]
        text, is_delta = _event_text(event)
        if text:
            if event_type == "result":
                final_text = text
            else:
                chunks.append((text, is_delta))
        if event_type in ("tool_use", "tool_result"):
            tool_events.append({
                "type": event_type,
                "name": event.get("name") or event.get("tool_name"),
                "id": event.get("id") or event.get("tool_use_id"),
            })
        error = _error_message(event)
        if error:
            fatal = event.get("fatal") is not False and event.get("is_fatal") is not False
            (errors if fatal or event_type == "result" else warnings).append(error)
        if event_type == "result":
            status = str(event.get("status")) if event.get("status") is not None else None
            stats = _result_stats(event)
    if malformed:
        warnings.append(f"Ignored {malformed} malformed JSONL line(s).")
    model_keys = list(dict.fromkeys([*([init_model] if init_model else []), *stats.get("models", {})]))
    cost = stats.get("cost_usd", stats.get("cost"))
    num_turns = stats.get("num_turns")
    return {
        "session_id": session_id,
        "session_ids": session_ids,
        "initialized": initialized,
        "response_text": _assemble_text(chunks, final_text),
        "errors": errors,
        "warnings": warnings,
        "tool_events": tool_events,
        "tool_count": len(tool_events),
        "stats": stats,
        "status": status,
        "cost_usd": float(cost) if is_real_number(cost) else None,
        "num_turns": int(num_turns) if is_real_number(num_turns) else None,
        "native_model_keys": model_keys,
    }


class GeminiAdapter(BackendAdapter):
    name = "gemini"
    supports_resume = True

    def probe(self, *, binary: str | None = None) -> dict[str, Any]:
        try:
            executable = _resolve_binary(binary)
        except RelayError as exc:
            return {"backend": self.name, "available": False, "error": exc.message}
        try:
            version_run = subprocess.run(
                [executable, "--version"], capture_output=True, text=True, encoding="utf-8",
                errors="replace", stdin=subprocess.DEVNULL, env=_clean_env(), timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {"backend": self.name, "available": False, "binary": executable, "error": str(exc)}
        version = (version_run.stdout or version_run.stderr or "").strip()
        result = {
            "backend": self.name, "available": version_run.returncode == 0, "binary": executable,
            "version": version, "supports_resume": True, "missing_flags": [],
        }
        if version_run.returncode != 0:
            return result
        try:
            help_run = subprocess.run(
                [executable, "--help"], capture_output=True, text=True, encoding="utf-8",
                errors="replace", stdin=subprocess.DEVNULL, env=_clean_env(), timeout=30,
            )
            help_text = (help_run.stdout or "") + (help_run.stderr or "")
            if help_run.returncode == 0:
                flags = set(re.findall(r"(?<![\w-])--([a-z][a-z0-9-]*)\b", help_text))
                result["missing_flags"] = sorted(set(REQUIRED_FLAGS) - flags)
            else:
                result["help_error"] = f"gemini --help exited {help_run.returncode}"
        except (OSError, subprocess.SubprocessError) as exc:
            result["help_error"] = str(exc)
        return result

    def resolve_model(
        self, model: str | None, effort: str | None, *, role: str,
        allow_opaque: bool = False, binary: str | None = None,
    ) -> tuple[str, str | None]:
        del allow_opaque, binary
        return _validate_inputs(role, model, effort), None

    def build_argv(
        self, *, binary: str, role: str, model: str, effort: str | None,
        resume_session_id: str | None, extra_tools: list[str] | None = None,
    ) -> list[str]:
        del extra_tools
        normalized_model = _validate_inputs(role, model, effort)
        resume = _validate_resume(resume_session_id)
        approval_mode = "auto_edit" if role == "worker" else "plan"
        argv = [binary, "--output-format", "stream-json", "--approval-mode", approval_mode]
        if resume:
            argv += ["--resume", resume]
        if normalized_model != "default":
            argv += ["--model", normalized_model]
        argv += ["-p", ""]
        return argv

    def run_round(
        self, *, prompt: str, cwd: Path, role: str, model: str, effort: str | None,
        resume_session_id: str | None, round_dir: Path, timeout: int, binary: str | None = None,
        extra_tools: list[str] | None = None, **_extra: Any,
    ) -> RoundResult:
        model = _validate_inputs(role, model, effort)
        executable = _resolve_binary(binary)
        argv = self.build_argv(
            binary=executable, role=role, model=model, effort=effort,
            resume_session_id=resume_session_id, extra_tools=extra_tools,
        )
        resume_session_id = _validate_resume(resume_session_id)
        round_dir.mkdir(parents=True, exist_ok=True)
        (round_dir / "prompt.txt").write_text(prompt, encoding="utf-8", newline="\n")
        out = run_cli(
            argv, cwd=cwd, stdin_text=prompt, env=_clean_env(), timeout=timeout,
            stdout_path=round_dir / "stdout.jsonl", stderr_path=round_dir / "stderr.log",
        )
        parsed = parse_gemini_jsonl(out.stdout)
        resumable = resolve_resumable_sid(
            parsed["session_id"], initialized=parsed["initialized"], resume_session_id=resume_session_id,
        )
        if out.timed_out:
            raise RelayError(
                "gemini_timeout", f"gemini timed out after {timeout}s",
                details={"native_session_id": resumable, "resumable": bool(resumable)},
            )
        detail = "; ".join(parsed["errors"] + parsed["warnings"]) or out.stderr or parsed["response_text"]
        details = {
            "exit_code": out.exit_code, "errors": parsed["errors"],
            "native_session_id": resumable, "resumable": bool(resumable),
        }
        if out.exit_code != 0:
            raise RelayError("gemini_nonzero_exit", f"gemini exited {out.exit_code}: {detail[:400]}", details=details)
        if parsed["errors"]:
            raise RelayError("gemini_error", f"gemini reported errors: {detail[:400]}", details=details)
        raw_sid = parsed["session_id"]
        valid_sid = validate_session_id(raw_sid)
        if resume_session_id and any(
            validate_session_id(candidate) != resume_session_id for candidate in parsed["session_ids"]
        ):
            raise RelayError(
                "gemini_session_mismatch", f"Expected resumed session {resume_session_id}, got {raw_sid!r}",
                details={"native_session_id": None, "resumable": False},
            )
        if parsed["initialized"] and raw_sid not in (None, "") and valid_sid is None:
            raise RelayError(
                "gemini_session_invalid", f"Gemini returned an invalid session ID: {raw_sid!r}",
                details={"native_session_id": None, "resumable": False},
            )
        sid = (valid_sid or resume_session_id) if parsed["initialized"] else None
        warnings = list(parsed["warnings"])
        if not parsed["initialized"]:
            warnings.append("Gemini output contained no recognized session event; resume unavailable.")
        elif not valid_sid:
            warnings.append("Gemini output omitted a valid session ID; resume confirmation unavailable.")
        return RoundResult(
            backend=self.name, model=model, effort=None, role=role, native_session_id=sid,
            response_text=parsed["response_text"], exit_code=out.exit_code, duration_ms=out.duration_ms,
            cost_usd=parsed["cost_usd"], num_turns=parsed["num_turns"],
            native_model_keys=parsed["native_model_keys"], warnings=warnings,
            raw_meta={
                "status": parsed["status"], "stats": parsed["stats"],
                "tool_count": parsed["tool_count"], "tool_events": parsed["tool_events"],
            },
        )
