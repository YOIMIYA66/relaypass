"""OpenCode CLI (`opencode run --format json`) headless backend adapter."""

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
STRIP_ENV_VARS = frozenset({"OPENCODE_PERMISSION", "OPENCODE_SESSION_ID", "OPENCODE_SESSION"})
REQUIRED_FLAGS = ("format", "session", "model")
INIT_EVENT_TYPES = frozenset({"init", "step_start", "message", "assistant", "result", "step_finish"})


def _resolve_binary(explicit: str | None = None) -> str:
    candidate = explicit or shutil.which("opencode")
    if not candidate:
        raise RelayError("opencode_missing", "opencode CLI not found on PATH; pass --binary or add opencode to PATH")
    return str(Path(candidate).resolve())


def _validate_inputs(role: str, model: str | None, effort: str | None) -> str:
    if role not in ROLES:
        raise RelayError("opencode_invalid_role", f"Unknown OpenCode role: {role!r}")
    if effort is not None:
        raise RelayError(
            "opencode_unsupported_effort",
            "OpenCode has no verified cross-version reasoning-effort flag; effort must be omitted.",
        )
    if model is None:
        return "default"
    if not isinstance(model, str):
        raise RelayError("opencode_invalid_model", f"Invalid OpenCode model: {model!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in model):
        raise RelayError("opencode_invalid_model", f"Invalid OpenCode model: {model!r}")
    normalized = model.strip()
    if normalized == "default":
        return "default"
    if not normalized or normalized.startswith("-"):
        raise RelayError("opencode_invalid_model", f"Invalid OpenCode model: {model!r}")
    return normalized


def _validate_resume(resume_session_id: str | None) -> str | None:
    if resume_session_id is None:
        return None
    valid = validate_session_id(resume_session_id)
    if valid is None:
        raise RelayError(
            "opencode_invalid_session_id",
            f"Invalid OpenCode resume session ID: {resume_session_id!r}",
            details={"native_session_id": None, "resumable": False},
        )
    return valid


def _clean_env(role: str | None = None) -> dict[str, str]:
    env = scrub_env(names=STRIP_ENV_VARS)
    if role is not None:
        if role not in ROLES:
            raise RelayError("opencode_invalid_role", f"Unknown OpenCode role: {role!r}")
        permission: dict[str, Any] = {"edit": "deny", "bash": "deny"}
        if role == "worker":
            permission = {"edit": "allow", "bash": {"*": "allow", "git push*": "deny", "git * push*": "deny"}}
        env["OPENCODE_PERMISSION"] = json.dumps(permission, separators=(",", ":"))
    return env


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
    part = event.get("part") if isinstance(event.get("part"), dict) else {}
    if event_type == "text":
        return _text_content(part.get("text") if "text" in part else event.get("text")), True
    if event_type in ("message", "assistant"):
        if event.get("role") == "user":
            return None, False
        delta = event.get("delta")
        if isinstance(delta, dict):
            return _text_content(delta.get("content") or delta.get("text")), True
        if isinstance(delta, str):
            return delta, True
        content = event.get("content") if "content" in event else part.get("text")
        return _text_content(content), delta is True
    if event_type in ("result", "step_finish"):
        for key in ("result", "response", "text", "content"):
            text = _text_content(event.get(key))
            if text:
                return text, False
        return _text_content(part.get("text")), False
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


def _session_id(event: dict[str, Any]) -> Any:
    for key in ("sessionID", "session_id", "sessionId"):
        if event.get(key) not in (None, ""):
            return event[key]
    part = event.get("part") if isinstance(event.get("part"), dict) else {}
    if part.get("sessionID") not in (None, ""):
        return part["sessionID"]
    session = event.get("session") if isinstance(event.get("session"), dict) else {}
    return session.get("id")


def _error_message(event: dict[str, Any]) -> str | None:
    raw = event.get("error")
    failed = event.get("type") == "error" or bool(raw) or event.get("is_error") is True or event.get("isError") is True
    if event.get("type") == "result" and str(event.get("status") or "").lower() == "error":
        failed = True
    if not failed:
        return None
    if isinstance(raw, dict):
        return str(raw.get("message") or raw)
    return str(raw or event.get("message") or event.get("response") or "OpenCode reported an error")


def _merge_numbers(target: dict[str, int | float], raw: Any) -> None:
    if isinstance(raw, dict):
        target.update({key: value for key, value in raw.items() if is_real_number(value)})


def parse_opencode_jsonl(stdout_text: str) -> dict[str, Any]:
    session_id: Any = None
    session_ids: list[Any] = []
    initialized = False
    chunks: list[tuple[str, bool]] = []
    final_text: str | None = None
    errors: list[str] = []
    usage: dict[str, int | float] = {}
    cost_usd: float | None = None
    num_turns: int | None = None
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
        event_session = _session_id(event)
        if event_session not in (None, ""):
            session_id = event_session
            session_ids.append(event_session)
        event_type = event.get("type")
        initialized = initialized or event_type in INIT_EVENT_TYPES
        text, is_delta = _event_text(event)
        if text:
            if event_type in ("result", "step_finish"):
                final_text = text
            else:
                chunks.append((text, is_delta))
        error = _error_message(event)
        if error:
            errors.append(error)
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        _merge_numbers(usage, event.get("usage"))
        _merge_numbers(usage, part.get("tokens"))
        for container in (event, part):
            for key in ("cost_usd", "total_cost_usd", "cost"):
                if is_real_number(container.get(key)):
                    cost_usd = float(container[key])
        if event_type == "step_finish":
            num_turns = (num_turns or 0) + 1
        if is_real_number(event.get("num_turns")):
            num_turns = int(event["num_turns"])
    warnings = [f"Ignored {malformed} malformed JSONL line(s)."] if malformed else []
    return {
        "session_id": session_id,
        "session_ids": session_ids,
        "initialized": initialized,
        "response_text": _assemble_text(chunks, final_text),
        "errors": errors,
        "warnings": warnings,
        "usage": usage,
        "cost_usd": cost_usd,
        "num_turns": num_turns,
    }


class OpenCodeAdapter(BackendAdapter):
    name = "opencode"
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
                [executable, "run", "--help"], capture_output=True, text=True, encoding="utf-8",
                errors="replace", stdin=subprocess.DEVNULL, env=_clean_env(), timeout=30,
            )
            help_text = (help_run.stdout or "") + (help_run.stderr or "")
            if help_run.returncode == 0:
                flags = set(re.findall(r"(?<![\w-])--([a-z][a-z0-9-]*)\b", help_text))
                result["missing_flags"] = sorted(set(REQUIRED_FLAGS) - flags)
            else:
                result["help_error"] = f"opencode run --help exited {help_run.returncode}"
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
        argv = [binary, "run", "--format", "json"]
        if resume:
            argv += ["--session", resume]
        if normalized_model != "default":
            argv += ["--model", normalized_model]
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
            argv, cwd=cwd, stdin_text=prompt, env=_clean_env(role), timeout=timeout,
            stdout_path=round_dir / "stdout.jsonl", stderr_path=round_dir / "stderr.log",
        )
        parsed = parse_opencode_jsonl(out.stdout)
        resumable = resolve_resumable_sid(
            parsed["session_id"], initialized=parsed["initialized"], resume_session_id=resume_session_id,
        )
        if out.timed_out:
            raise RelayError(
                "opencode_timeout", f"opencode timed out after {timeout}s",
                details={"native_session_id": resumable, "resumable": bool(resumable)},
            )
        detail = "; ".join(parsed["errors"]) or out.stderr or parsed["response_text"]
        details = {
            "exit_code": out.exit_code, "errors": parsed["errors"],
            "native_session_id": resumable, "resumable": bool(resumable),
        }
        if out.exit_code != 0:
            raise RelayError("opencode_nonzero_exit", f"opencode exited {out.exit_code}: {detail[:400]}", details=details)
        if parsed["errors"]:
            raise RelayError("opencode_error", f"opencode reported errors: {detail[:400]}", details=details)
        raw_sid = parsed["session_id"]
        valid_sid = validate_session_id(raw_sid)
        if resume_session_id and any(
            validate_session_id(candidate) != resume_session_id for candidate in parsed["session_ids"]
        ):
            raise RelayError(
                "opencode_session_mismatch", f"Expected resumed session {resume_session_id}, got {raw_sid!r}",
                details={"native_session_id": None, "resumable": False},
            )
        if parsed["initialized"] and raw_sid not in (None, "") and valid_sid is None:
            raise RelayError(
                "opencode_session_invalid", f"OpenCode returned an invalid session ID: {raw_sid!r}",
                details={"native_session_id": None, "resumable": False},
            )
        sid = (valid_sid or resume_session_id) if parsed["initialized"] else None
        warnings = list(parsed["warnings"])
        if not parsed["initialized"]:
            warnings.append("OpenCode output contained no recognized session event; resume unavailable.")
        elif not valid_sid:
            warnings.append("OpenCode output omitted a valid session ID; resume confirmation unavailable.")
        return RoundResult(
            backend=self.name, model=model, effort=None, role=role, native_session_id=sid,
            response_text=parsed["response_text"], exit_code=out.exit_code, duration_ms=out.duration_ms,
            cost_usd=parsed["cost_usd"], num_turns=parsed["num_turns"], warnings=warnings,
            raw_meta={"usage": parsed["usage"]},
        )
