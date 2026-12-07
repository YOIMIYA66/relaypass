"""DeepSeek Harness (`dsh`) headless CLI backend adapter with per-round patch isolation."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..core import RelayError, RoundResult
from ..process import run_cli
from .base import BackendAdapter, resolve_resumable_sid, scrub_env, validate_session_id

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

SUPPORTED_EFFORTS = ("off", "low", "high", "max")

ROLE_PERMISSION_MODES: dict[str, str] = {
    "worker": "workspace-write",
    "reviewer": "read-only",
    "readonly": "read-only",
}

STRIP_ENV_VARS = frozenset({"DSH_SESSION_ID", "DEEPSEEK_HARNESS_SESSION"})

REQUIRED_FLAGS = ("profile", "json", "session-id", "permission-mode", "approval-policy", "patch")

DEFAULT_MODEL_PATCH_ID = "agent-default-model"
PATCH_FILENAME = "dsh_patch.json"

INIT_EVENT_TYPES = frozenset(
    {"session", "tool_call", "tool/call", "text", "message", "assistant_message", "assistant/message"}
)
TERMINAL_EVENT_TYPES = frozenset({"final", "result", "done", "turn/end"})
FULL_TEXT_FIELDS = ("text", "result", "response", "answer", "output", "content")


def _session_error(code: str, message: str) -> RelayError:
    return RelayError(code, message, details={"native_session_id": None, "resumable": False})


def _resolve_binary(explicit: str | None = None) -> str:
    cand = explicit or shutil.which("dsh")
    if not cand:
        raise RelayError("dsh_missing", "dsh not found on PATH; pass --binary or add dsh to PATH")
    return str(Path(cand).resolve())


def _clean_env() -> dict[str, str]:
    return scrub_env(names=STRIP_ENV_VARS)


def _quick_call(binary: str, *args: str) -> str:
    try:
        r = subprocess.run(
            [binary, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, env=_clean_env(), timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RelayError("dsh_probe_failed", f"dsh {' '.join(args)} failed: {exc}") from exc
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip()[:240]
        raise RelayError("dsh_probe_failed", f"dsh {' '.join(args)} exited {r.returncode}: {detail}")
    return ANSI_RE.sub("", r.stdout or r.stderr or "").strip()


def validate_effort(effort: str | None) -> str | None:
    if effort is not None and effort not in SUPPORTED_EFFORTS:
        raise RelayError(
            "dsh_unsupported_effort",
            f"dsh does not support reasoning effort {effort!r}; supported: {', '.join(SUPPORTED_EFFORTS)}",
            details={"effort": effort, "supported_efforts": list(SUPPORTED_EFFORTS)},
        )
    return effort


def build_model_patch(model: str | None, effort: str | None) -> list[dict[str, Any]]:
    """Build the `--patch` payload; `<provider>/<model>` is split on the first slash."""
    config: dict[str, Any] = {}
    name = (model or "").strip()
    if name and name != "default":
        if "/" in name:
            provider, model_name = name.split("/", 1)
        else:
            provider, model_name = "", name
        if not model_name.strip():
            raise RelayError("dsh_model_invalid", f"Model {model!r} has an empty model name after its provider")
        config["model"] = model_name.strip()
        if provider.strip():
            config["provider"] = provider.strip()
    if effort:
        config["reasoningEffort"] = effort
    return [{"id": DEFAULT_MODEL_PATCH_ID, "config": config}]


def write_round_patch(round_dir: Path, model: str | None, effort: str | None) -> Path | None:
    """Write the isolated per-round patch file only when a model or effort is requested."""
    patch = build_model_patch(model, effort)
    if not patch[0]["config"]:
        return None
    round_dir.mkdir(parents=True, exist_ok=True)
    path = round_dir / PATCH_FILENAME
    path.write_text(json.dumps(patch, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return path


def _text_from(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(
            blk["text"] for blk in value if isinstance(blk, dict) and isinstance(blk.get("text"), str)
        )
    return ""


def _event_text(ev: dict[str, Any]) -> tuple[str, bool]:
    """Return (text piece, is_delta); only the first non-empty text field of an event counts."""
    delta = ev.get("delta")
    if isinstance(delta, str) and delta:
        return delta, True
    for field in FULL_TEXT_FIELDS:
        text = _text_from(ev.get(field))
        if text:
            return text, False
    return "", False


def _session_id_of(ev: dict[str, Any]) -> Any:
    session = ev.get("session")
    sid = ev.get("sessionId") or ev.get("session_id")
    if not sid and isinstance(session, dict):
        sid = session.get("id")
    return sid


def _event_error(ev: dict[str, Any]) -> str:
    """Return a non-empty message when the event signals failure, else ''."""
    reason = ev.get("reason")
    reason = reason if isinstance(reason, dict) else {}
    error = ev.get("error")
    flagged = (
        str(ev.get("type") or "") == "error"
        or reason.get("kind") == "error"
        or bool(error)
        or ev.get("isError") is True
        or ev.get("is_error") is True
    )
    if not flagged:
        return ""
    candidates = (error, reason.get("message"), ev.get("message"), _event_text(ev)[0])
    for candidate in candidates:
        if isinstance(candidate, dict):
            candidate = candidate.get("message") or candidate.get("error")
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return f"dsh reported an error event (type={ev.get('type')!r})"


def parse_dsh_jsonl(stdout_text: str) -> dict[str, Any]:
    """Parse `dsh --json` NDJSON into session_id, response text, errors, and initialization state."""
    session_id: Any = None
    pieces: list[str] = []
    carry = False
    terminal_reply = ""
    errors: list[str] = []
    initialized = False
    turn_count = 0
    event_count = 0

    for raw in (stdout_text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        event_count += 1
        sid = _session_id_of(ev)
        if sid:
            session_id = sid
        error = _event_error(ev)
        if error:
            errors.append(error)
            continue
        ev_type = str(ev.get("type") or "")
        if ev_type in TERMINAL_EVENT_TYPES:
            initialized = True
            turn_count += 1
            piece = _event_text(ev)[0]
            if piece:
                terminal_reply = piece
            continue
        if ev_type in INIT_EVENT_TYPES:
            initialized = True
        piece, is_delta = _event_text(ev)
        if piece:
            if is_delta and carry and pieces:
                pieces[-1] += piece
            else:
                pieces.append(piece)
            carry = is_delta

    return {
        "session_id": session_id,
        "response_text": terminal_reply or "\n".join(p for p in pieces if p.strip()),
        "errors": errors,
        "initialized": initialized,
        "turn_count": turn_count,
        "event_count": event_count,
    }


def clean_stderr(stderr_text: str) -> str:
    """Drop noisy `dsh: reasoning:` progress lines and ANSI escapes from stderr."""
    kept = [
        line
        for line in ANSI_RE.sub("", stderr_text or "").splitlines()
        if not line.strip().startswith("dsh: reasoning:")
    ]
    return "\n".join(kept).strip()


class DshAdapter(BackendAdapter):
    name = "dsh"
    supports_resume = True

    def probe(self, *, binary: str | None = None) -> dict[str, Any]:
        try:
            exe = _resolve_binary(binary)
        except RelayError as exc:
            return {"backend": self.name, "available": False, "error": exc.message}
        try:
            version = _quick_call(exe, "--version")
            help_txt = _quick_call(exe, "--help")
            flags = set(re.findall(r"(?<![\w-])--([a-z][a-z0-9-]*)\b", help_txt))
            missing = sorted(set(REQUIRED_FLAGS) - flags)
        except RelayError as exc:
            return {"backend": self.name, "available": False, "binary": exe, "error": exc.message}
        return {
            "backend": self.name,
            "available": not missing,
            "binary": exe,
            "version": version,
            "supports_resume": True,
            "missing_flags": missing,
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
        del role, allow_opaque, binary  # Vendor neutrality: accept any model string verbatim.
        build_model_patch(model, None)
        return (model or "").strip() or "default", validate_effort(effort)

    def build_argv(
        self,
        *,
        binary: str,
        cwd: Path,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
        patch_path: Path | None = None,
    ) -> list[str]:
        del cwd, model  # cwd is the process working dir; model/effort travel only via the isolated patch file.
        validate_effort(effort)
        if resume_session_id:
            valid_resume = validate_session_id(resume_session_id)
            if valid_resume is None:
                raise _session_error("dsh_session_invalid", f"Invalid dsh resume session ID: {resume_session_id!r}")
            resume_session_id = valid_resume
        argv = [binary, "--profile", "headless"]
        if patch_path is not None:
            argv += ["--patch", str(patch_path)]
        argv.append("--json")
        if resume_session_id:
            argv += ["--session-id", resume_session_id]
        argv += [
            "--permission-mode", ROLE_PERMISSION_MODES.get(role, "read-only"), "--approval-policy", "never", "-",
        ]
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
    ) -> RoundResult:
        del extra_tools, max_output_tokens, max_model_request_retries
        effort = validate_effort(effort)
        exe = _resolve_binary(binary)
        patch_path = write_round_patch(round_dir, model, effort)
        argv = self.build_argv(
            binary=exe,
            cwd=cwd,
            role=role,
            model=model,
            effort=effort,
            resume_session_id=resume_session_id,
            patch_path=patch_path,
        )
        out = run_cli(
            argv,
            cwd=cwd,
            stdin_text=prompt,
            env=_clean_env(),
            timeout=timeout,
            stdout_path=round_dir / "stdout.jsonl",
            stderr_path=round_dir / "stderr.log",
        )
        parsed = parse_dsh_jsonl(out.stdout)
        resumable_sid = resolve_resumable_sid(
            parsed["session_id"],
            initialized=parsed["initialized"],
            resume_session_id=resume_session_id,
        )
        session_details = {"native_session_id": resumable_sid, "resumable": bool(resumable_sid)}
        if out.timed_out:
            raise RelayError(
                "dsh_timeout",
                f"dsh timed out after {timeout}s",
                details={"errors": parsed["errors"], **session_details},
            )
        stderr_text = clean_stderr(out.stderr)
        if out.exit_code != 0:
            detail = "; ".join(parsed["errors"]) or stderr_text or parsed["response_text"]
            raise RelayError(
                "dsh_nonzero_exit",
                f"dsh exited {out.exit_code}: {detail[:400]}",
                details={"exit_code": out.exit_code, "errors": parsed["errors"], **session_details},
            )
        if parsed["errors"]:
            raise RelayError(
                "dsh_error",
                f"dsh reported errors: {'; '.join(parsed['errors'])[:400]}",
                details={"errors": parsed["errors"], **session_details},
            )
        if not parsed["event_count"]:
            raise _session_error(
                "dsh_no_output", f"dsh exited 0 but emitted no JSON events: {stderr_text[:400] or 'empty stdout'}"
            )

        raw_sid = parsed["session_id"]
        valid_sid = validate_session_id(raw_sid)
        if raw_sid:
            if valid_sid is None:
                raise _session_error("dsh_session_invalid", f"dsh returned an invalid session ID: {raw_sid!r}")
            if resume_session_id and valid_sid != resume_session_id:
                raise _session_error(
                    "dsh_session_mismatch", f"Expected resumed session {resume_session_id}, got {valid_sid}"
                )
        sid = valid_sid or resume_session_id
        warnings: list[str] = []
        if not sid:
            warnings.append("dsh JSONL output did not contain a session ID; multi-turn resume unavailable.")

        return RoundResult(
            backend=self.name,
            model=model,
            effort=effort,
            role=role,
            native_session_id=sid,
            response_text=parsed["response_text"],
            exit_code=out.exit_code,
            duration_ms=out.duration_ms,
            num_turns=parsed["turn_count"],
            warnings=warnings,
            raw_meta={
                "permission_mode": ROLE_PERMISSION_MODES.get(role, "read-only"),
                "patch_path": str(patch_path) if patch_path else None,
            },
        )
