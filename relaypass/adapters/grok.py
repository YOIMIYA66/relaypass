"""xAI Grok Build CLI (`grok -p --output-format streaming-json`) backend adapter."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..core import RelayError, RoundResult
from ..process import run_cli
from .base import BackendAdapter, resolve_resumable_sid, scrub_env
from ._stream import parse_stream, settle_session, validate_model, validate_resume

ROLES = ("worker", "reviewer", "readonly")
STRIP_ENV_VARS = frozenset({"GROK_SESSION_ID", "XAI_SESSION_ID"})
INIT_EVENT_TYPES = frozenset({"init", "system", "session", "message", "assistant", "result", "final"})
TERMINAL_TYPES = frozenset({"result", "final"})
SESSION_KEYS = ("session_id", "sessionId")
COST_KEYS = ("cost_usd", "total_cost_usd", "cost")
SKIPPED_ROLES = ("user", "tool", "system")
WORKER_FLAGS = ("--permission-mode", "acceptEdits", "--deny", "git push*", "--deny", "git * push*")
READONLY_FLAGS = ("--sandbox", "read-only", "--permission-mode", "dontAsk")


def _resolve_binary(explicit: str | None = None) -> str:
    cand = explicit or shutil.which("grok")
    if not cand:
        raise RelayError("grok_missing", "grok CLI not found on PATH; pass --binary or add grok to PATH")
    return str(Path(cand).resolve())


def _clean_env() -> dict[str, str]:
    return scrub_env(names=STRIP_ENV_VARS)


def _validate_role(role: str) -> str:
    if role not in ROLES:
        raise RelayError("grok_invalid_role", f"Invalid role {role!r} for --backend grok (valid: {', '.join(ROLES)})")
    return role


def _validate_model(model: str | None) -> str:
    return validate_model(model, "grok")


def _validate_effort(effort: str | None) -> None:
    if effort is not None:
        raise RelayError(
            "grok_unsupported_effort",
            f"The grok CLI has no reasoning effort flag, so effort {effort!r} cannot be honored; "
            "omit --effort for --backend grok.",
        )


def parse_stream_json(stdout_text: str) -> dict[str, Any]:
    """Parse `grok --output-format streaming-json` JSONL into session, text, error, and usage info."""
    return parse_stream(
        stdout_text,
        session_keys=SESSION_KEYS,
        terminal_types=TERMINAL_TYPES,
        init_event_types=INIT_EVENT_TYPES,
        nested_session=True,
    )


def _settle_session(raw_sid: str | None, resume_session_id: str | None, initialized: bool) -> tuple[str | None, list[str]]:
    return settle_session(raw_sid, resume_session_id, initialized, "grok", "grok")


class GrokAdapter(BackendAdapter):
    name = "grok"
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
        _validate_effort(effort)
        return _validate_model(model), None

    def build_argv(
        self,
        *,
        binary: str,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
        prompt_file: Path,
    ) -> list[str]:
        _validate_role(role)
        model = _validate_model(model)
        _validate_effort(effort)
        resume_session_id = validate_resume(resume_session_id, "grok", "grok")
        argv = [
            binary, "-p", "--prompt-file", str(prompt_file),
            "--output-format", "streaming-json", "--no-auto-update",
        ]
        argv += list(WORKER_FLAGS if role == "worker" else READONLY_FLAGS)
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
        round_dir.mkdir(parents=True, exist_ok=True)
        # The prompt travels through a file in round_dir to stay under Windows 8191-char argv limits.
        prompt_file = round_dir / "prompt.md"
        argv = self.build_argv(
            binary=exe,
            role=role,
            model=model,
            effort=effort,
            resume_session_id=resume_session_id,
            prompt_file=prompt_file,
        )
        prompt_file.write_text(prompt, encoding="utf-8", newline="\n")
        out = run_cli(
            argv,
            cwd=cwd,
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
                "grok_timeout",
                f"grok timed out after {timeout}s",
                details={"native_session_id": resumable_sid, "resumable": bool(resumable_sid)},
            )
        if out.exit_code != 0:
            detail = "; ".join(parsed["errors"]) or out.stderr or parsed["response_text"]
            raise RelayError(
                "grok_nonzero_exit",
                f"grok exited {out.exit_code}: {detail[:400]}",
                details={
                    "exit_code": out.exit_code,
                    "native_session_id": resumable_sid,
                    "resumable": bool(resumable_sid),
                },
            )
        if parsed["errors"]:
            raise RelayError(
                "grok_error",
                f"grok reported errors: {'; '.join(parsed['errors'])[:400]}",
                details={"native_session_id": resumable_sid, "resumable": bool(resumable_sid)},
            )

        sid, warnings = _settle_session(parsed["session_id"], resume_session_id, parsed["initialized"])
        if parsed["malformed_lines"]:
            warnings.append(
                f"grok stdout contained {parsed['malformed_lines']} malformed JSON line(s); they were ignored."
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
            raw_meta={"usage": parsed["usage"]},
        )
