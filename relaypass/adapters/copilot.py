"""GitHub Copilot CLI (`copilot --output-format json`) backend adapter."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..core import RelayError, RoundResult
from ..process import run_cli
from .base import BackendAdapter

STRIP_ENV_VARS = frozenset({"COPILOT_SESSION_ID"})


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in STRIP_ENV_VARS}


def _resolve_binary(explicit: str | None = None) -> str:
    cand = explicit or shutil.which("copilot")
    if not cand:
        raise RelayError("copilot_missing", "copilot CLI not found on PATH; pass --binary or add copilot to PATH")
    return str(Path(cand).resolve())


def parse_copilot_jsonl(stdout_text: str) -> dict[str, Any]:
    """Parse `copilot --output-format json` JSONL lines into session_id and final text."""
    session_id: str | None = None
    chunks: list[str] = []
    final_result: str | None = None
    errors: list[str] = []

    for raw in (stdout_text or "").splitlines():
        ln = raw.strip()
        if not ln:
            continue
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue

        for key in ("session_id", "sessionId", "thread_id", "conversation_id"):
            val = ev.get(key)
            if isinstance(val, str) and val.strip():
                session_id = val.strip()
                break

        ev_type = str(ev.get("type") or "").lower()
        if ev_type in ("error", "session.error"):
            msg = ev.get("message") or ev.get("error") or str(ev)
            errors.append(str(msg))
        elif ev_type == "result" and isinstance(ev.get("result"), str):
            final_result = ev["result"]
        else:
            # Handle assistant.message / message / content shapes defensively.
            data = ev.get("data") if isinstance(ev.get("data"), dict) else ev
            content = data.get("content") if isinstance(data, dict) else None
            if isinstance(content, str) and content.strip() and ev_type in (
                "assistant.message",
                "assistant",
                "message",
                "response",
            ):
                chunks.append(content)
            elif isinstance(data, dict) and isinstance(data.get("text"), str) and ev_type in (
                "assistant.message",
                "assistant",
                "message",
            ):
                chunks.append(data["text"])

    response_text = final_result if final_result is not None else (chunks[-1] if chunks else "")
    return {
        "session_id": session_id,
        "response_text": response_text,
        "errors": errors,
    }


class CopilotAdapter(BackendAdapter):
    name = "copilot"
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
                timeout=20,
            )
            raw_ver = (r.stdout or r.stderr or "").strip()
            ver = raw_ver.splitlines()[0].strip() if raw_ver else ""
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
        return (model or "default"), effort

    def build_argv(
        self,
        *,
        binary: str,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
    ) -> list[str]:
        argv = [binary, "--output-format", "json", "--silent"]
        if role == "worker":
            argv += [
                "--allow-all-tools",
                "--deny-tool",
                "shell(git commit)",
                "--deny-tool",
                "shell(git push)",
                "--deny-tool",
                "shell(git reset)",
            ]
        elif role == "reviewer":
            argv += [
                "--allow-tool",
                "shell",
                "--deny-tool",
                "write",
                "--deny-tool",
                "shell(git commit)",
                "--deny-tool",
                "shell(git push)",
                "--deny-tool",
                "shell(git reset)",
            ]
        else:
            argv += ["--deny-tool", "write", "--deny-tool", "shell"]

        if model and model != "default":
            argv += ["--model", model]
        if effort:
            argv += ["--reasoning-effort", effort]
        if resume_session_id:
            argv.append(f"--resume={resume_session_id}")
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
        **_extra: Any,
    ) -> RoundResult:
        exe = _resolve_binary(binary)
        argv = self.build_argv(
            binary=exe,
            role=role,
            model=model,
            effort=effort,
            resume_session_id=resume_session_id,
        )
        # Pipe prompt via stdin to avoid Windows .CMD 8191-char & metacharacter quoting issues.
        out = run_cli(
            argv,
            cwd=cwd,
            stdin_text=prompt,
            env=_clean_env(),
            timeout=timeout,
            stdout_path=round_dir / "stdout.jsonl",
            stderr_path=round_dir / "stderr.log",
        )
        if out.timed_out:
            parsed = parse_copilot_jsonl(out.stdout)
            sid = parsed["session_id"]
            raise RelayError(
                "copilot_timeout",
                f"copilot timed out after {timeout}s",
                details={"native_session_id": sid, "resumable": bool(sid)},
            )

        parsed = parse_copilot_jsonl(out.stdout)
        if out.exit_code != 0:
            detail = "; ".join(parsed["errors"]) or out.stderr or parsed["response_text"]
            raise RelayError(
                "copilot_nonzero_exit",
                f"copilot exited {out.exit_code}: {detail[:400]}",
                details={
                    "exit_code": out.exit_code,
                    "errors": parsed["errors"],
                    "native_session_id": parsed["session_id"],
                    "resumable": bool(parsed["session_id"]),
                },
            )
        if parsed["errors"]:
            raise RelayError(
                "copilot_error",
                f"copilot reported errors: {'; '.join(parsed['errors'])[:400]}",
                details={"errors": parsed["errors"], "native_session_id": parsed["session_id"]},
            )
        if resume_session_id and parsed["session_id"] and parsed["session_id"] != resume_session_id:
            raise RelayError(
                "copilot_session_mismatch",
                f"Expected resumed session {resume_session_id}, got {parsed['session_id']}",
            )

        sid = parsed["session_id"] or resume_session_id
        warnings: list[str] = []
        if not sid:
            warnings.append("Copilot JSONL output did not expose a session_id; resume unavailable.")

        return RoundResult(
            backend=self.name,
            model=model,
            effort=effort,
            role=role,
            native_session_id=sid,
            response_text=parsed["response_text"],
            exit_code=out.exit_code,
            duration_ms=out.duration_ms,
            warnings=warnings,
        )
