"""Cursor CLI (`cursor-agent -p --output-format stream-json`) backend adapter."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..core import RelayError, RoundResult
from ..process import run_cli
from .base import BackendAdapter, is_real_number, resolve_resumable_sid, scrub_env, validate_session_id

ROLES = ("worker", "reviewer", "readonly")
STRIP_ENV_VARS = frozenset({"CURSOR_SESSION_ID", "CURSOR_CHAT_ID"})
INIT_EVENT_TYPES = frozenset({"init", "system", "session", "message", "assistant", "result", "final"})
TERMINAL_TYPES = frozenset({"result", "final"})
SESSION_KEYS = ("session_id", "chat_id", "sessionId")
COST_KEYS = ("cost_usd", "total_cost_usd", "cost")
SKIPPED_ROLES = ("user", "tool", "system")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _resolve_binary(explicit: str | None = None) -> str:
    cand = explicit or shutil.which("cursor-agent") or shutil.which("agent")
    if not cand:
        raise RelayError("cursor_missing", "cursor-agent CLI not found on PATH; pass --binary or add it to PATH")
    return str(Path(cand).resolve())


def _clean_env() -> dict[str, str]:
    return scrub_env(names=STRIP_ENV_VARS)


def _validate_role(role: str) -> str:
    if role not in ROLES:
        raise RelayError(
            "cursor_invalid_role",
            f"Invalid role {role!r} for --backend cursor (valid: {', '.join(ROLES)})",
        )
    return role


def _validate_model(model: str | None) -> str:
    cand = model.strip() if isinstance(model, str) else model
    if cand is None or cand == "default":
        return "default"
    if not isinstance(cand, str) or not cand or cand.startswith("-") or _CONTROL_CHARS_RE.search(cand):
        raise RelayError("cursor_invalid_model", f"Invalid model {model!r} for --backend cursor")
    return cand


def _validate_effort(effort: str | None) -> None:
    if effort is not None:
        raise RelayError(
            "cursor_unsupported_effort",
            f"The cursor-agent CLI has no reasoning effort flag, so effort {effort!r} cannot be honored; "
            "omit --effort for --backend cursor.",
        )


def _text_of(content: Any) -> str | None:
    """Extract text from a string, a {text, content} mapping, or a list of text blocks."""
    if isinstance(content, str):
        return content or None
    if isinstance(content, dict):
        return _text_of(content.get("text")) or _text_of(content.get("content"))
    if isinstance(content, list):
        return "".join(_text_of(block) or "" for block in content) or None
    return None


def _event_text(ev: dict[str, Any], ev_type: str) -> tuple[str | None, str | None, str | None]:
    """Return (delta, complete message, terminal) text pieces carried by one event."""
    nested = ev.get("message") if isinstance(ev.get("message"), dict) else {}
    role = str(ev.get("role") or nested.get("role") or "").lower()
    if role in SKIPPED_ROLES:
        return None, None, None
    delta = _text_of(ev.get("delta"))
    if delta is None and "delta" in ev_type:
        delta = _text_of(ev.get("text")) or _text_of(ev.get("content"))
    if delta:
        return delta, None, None
    if ev_type in TERMINAL_TYPES:
        for key in ("result", "final", "text", "content"):
            final = _text_of(ev.get(key))
            if final:
                return None, None, final
    if ev_type in ("message", "assistant") or "assistant" in ev_type or "message" in ev_type:
        message = _text_of(ev.get("message")) or _text_of(ev.get("content")) or _text_of(ev.get("text"))
        if message:
            return None, message, None
    return None, None, None


def _squash(text: str) -> str:
    return " ".join(text.split())


def _merge_text(streamed: str, final: str) -> str:
    """Combine streamed and terminal text without repeating content either side already carries."""
    if not streamed.strip():
        return final
    if not final.strip():
        return streamed
    left, right = _squash(streamed), _squash(final)
    if left in right:
        return final
    if right in left:
        return streamed
    return streamed + "\n" + final


def _error_text(ev: dict[str, Any], ev_type: str) -> str | None:
    """Return the failure message when an event reports an error, else None."""
    err = ev.get("error")
    subtype = str(ev.get("subtype") or "").lower()
    failed = (
        ev_type == "error"
        or subtype == "error"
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


def _session_id(ev: dict[str, Any]) -> str | None:
    for key in SESSION_KEYS:
        val = ev.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def parse_stream_json(stdout_text: str) -> dict[str, Any]:
    """Parse `cursor-agent --output-format stream-json` JSONL into session, text, error, and usage info."""
    session_id: str | None = None
    deltas: list[str] = []
    messages: list[str] = []
    final_text = ""
    errors: list[str] = []
    usage: dict[str, Any] = {}
    cost_usd: float | None = None
    duration_ms: float | None = None
    num_turns: int | None = None
    initialized = False
    malformed = 0

    for raw in stdout_text.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        try:
            ev = json.loads(ln)
        except ValueError:
            ev = None
        if not isinstance(ev, dict):
            malformed += 1
            continue
        ev_type = str(ev.get("type") or "").lower()
        sid = _session_id(ev)
        if sid:
            session_id = sid
        if ev_type in INIT_EVENT_TYPES:
            initialized = True
        error = _error_text(ev, ev_type)
        if error:
            errors.append(error)
        delta, message, final = _event_text(ev, ev_type)
        if delta:
            deltas.append(delta)
        if message:
            messages.append(message)
        if final:
            final_text = final
        for key in COST_KEYS:
            if is_real_number(ev.get(key)):
                cost_usd = float(ev[key])
        if is_real_number(ev.get("duration_ms")):
            duration_ms = float(ev["duration_ms"])
        if is_real_number(ev.get("num_turns")):
            num_turns = int(ev["num_turns"])
        if isinstance(ev.get("usage"), dict):
            numeric = {key: val for key, val in ev["usage"].items() if is_real_number(val)}
            if numeric:
                usage = numeric

    return {
        "session_id": session_id,
        "response_text": _merge_text(_merge_text("".join(deltas), "\n".join(messages)), final_text),
        "errors": errors,
        "initialized": initialized,
        "malformed_lines": malformed,
        "usage": usage,
        "cost_usd": cost_usd,
        "duration_ms": duration_ms,
        "num_turns": num_turns,
    }


def _settle_session(raw_sid: str | None, resume_session_id: str | None, initialized: bool) -> tuple[str | None, list[str]]:
    """Validate the session reported on stdout; never adopt an ID that differs from the resumed one."""
    valid_sid = resolve_resumable_sid(raw_sid, initialized=initialized, resume_session_id=resume_session_id)
    if raw_sid and initialized:
        if validate_session_id(raw_sid) is None:
            raise RelayError(
                "cursor_invalid_session_id",
                f"cursor-agent returned an invalid session ID: {raw_sid!r}",
                details={"native_session_id": None, "resumable": False},
            )
        if resume_session_id is not None and valid_sid != resume_session_id:
            raise RelayError(
                "cursor_session_mismatch",
                f"Expected resumed session {resume_session_id}, got {raw_sid}",
                details={"native_session_id": None, "resumable": False},
            )
    warnings: list[str] = []
    sid = valid_sid or (resume_session_id if initialized and not raw_sid else None)
    if not sid:
        warnings.append("cursor-agent JSONL output did not contain a session_id; resume unavailable.")
    return sid, warnings


class CursorAdapter(BackendAdapter):
    name = "cursor"
    supports_resume = True

    def probe(self, *, binary: str | None = None) -> dict[str, Any]:
        try:
            exe = _resolve_binary(binary)
        except RelayError as exc:
            return {"backend": self.name, "available": False, "error": exc.message}
        try:
            r = subprocess.run(
                [exe, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                env=_clean_env(),
                timeout=30,
            )
            ver = (r.stdout or r.stderr or "").strip()
            ok = r.returncode == 0
        except (OSError, subprocess.SubprocessError) as exc:
            return {"backend": self.name, "available": False, "binary": exe, "error": str(exc)}
        return {
            "backend": self.name,
            "available": ok,
            "binary": exe,
            "version": ver,
            "supports_resume": True,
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
        _validate_role(role)
        return _validate_model(model), _validate_effort(effort)

    def build_argv(
        self,
        *,
        binary: str,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
    ) -> list[str]:
        _validate_role(role)
        model = _validate_model(model)
        _validate_effort(effort)
        if resume_session_id is not None:
            valid_resume = validate_session_id(resume_session_id)
            if valid_resume is None:
                raise RelayError(
                    "cursor_invalid_session_id",
                    f"Invalid cursor-agent resume session ID: {resume_session_id!r}",
                    details={"native_session_id": None, "resumable": False},
                )
            resume_session_id = valid_resume
        argv = [binary, "-p", "--output-format", "stream-json"]
        if role == "worker":
            # Unattended edits in print mode require --force; read-only roles stay blocked by default.
            argv.append("--force")
        if resume_session_id is not None:
            argv += ["--resume", resume_session_id]
        if model != "default":
            argv += ["--model", model]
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
        **_extra: Any,
    ) -> RoundResult:
        exe = _resolve_binary(binary)
        model = _validate_model(model)
        argv = self.build_argv(
            binary=exe,
            role=role,
            model=model,
            effort=effort,
            resume_session_id=resume_session_id,
        )
        # Pipe prompt via stdin to stay under Windows 8191-char argv limits and avoid shell metacharacters.
        out = run_cli(
            argv,
            cwd=cwd,
            stdin_text=prompt,
            env=_clean_env(),
            timeout=timeout,
            stdout_path=round_dir / "stdout.jsonl",
            stderr_path=round_dir / "stderr.log",
        )
        parsed = parse_stream_json(out.stdout)
        resumable_sid = resolve_resumable_sid(
            parsed["session_id"],
            initialized=parsed["initialized"],
            resume_session_id=resume_session_id,
        )
        if out.timed_out:
            raise RelayError(
                "cursor_timeout",
                f"cursor-agent timed out after {timeout}s",
                details={"native_session_id": resumable_sid, "resumable": bool(resumable_sid)},
            )
        if out.exit_code != 0:
            detail = "; ".join(parsed["errors"]) or out.stderr or parsed["response_text"]
            raise RelayError(
                "cursor_nonzero_exit",
                f"cursor-agent exited {out.exit_code}: {detail[:400]}",
                details={
                    "exit_code": out.exit_code,
                    "native_session_id": resumable_sid,
                    "resumable": bool(resumable_sid),
                },
            )
        if parsed["errors"]:
            raise RelayError(
                "cursor_error",
                f"cursor-agent reported errors: {'; '.join(parsed['errors'])[:400]}",
                details={"native_session_id": resumable_sid, "resumable": bool(resumable_sid)},
            )

        sid, warnings = _settle_session(parsed["session_id"], resume_session_id, parsed["initialized"])
        if parsed["malformed_lines"]:
            warnings.append(
                f"cursor-agent stdout contained {parsed['malformed_lines']} malformed JSON line(s); they were ignored."
            )

        return RoundResult(
            backend=self.name,
            model=model,
            effort=None,
            role=role,
            native_session_id=sid,
            response_text=parsed["response_text"],
            exit_code=out.exit_code,
            duration_ms=out.duration_ms,
            cost_usd=parsed["cost_usd"],
            num_turns=parsed["num_turns"],
            warnings=warnings,
            raw_meta={"usage": parsed["usage"], "duration_ms": parsed["duration_ms"]},
        )
