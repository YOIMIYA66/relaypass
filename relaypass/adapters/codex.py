"""Codex CLI (`codex exec` / `codex exec resume`) backend adapter."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..core import RelayError, RoundResult
from ..process import run_cli
from .base import BackendAdapter, resolve_resumable_sid, scrub_env, validate_session_id

ROLE_SANDBOX: dict[str, str] = {
    "worker": "workspace-write",
    "reviewer": "read-only",
    "readonly": "read-only",
}

STRIP_ENV_VARS = frozenset({"CODEX_THREAD_ID", "CODEX_SESSION_ID"})


def _resolve_binary(explicit: str | None = None) -> str:
    cand = explicit or shutil.which("codex")
    if not cand:
        raise RelayError("codex_missing", "codex CLI not found on PATH; pass --binary or add codex to PATH")
    return str(Path(cand).resolve())


def _clean_env() -> dict[str, str]:
    return scrub_env(names=STRIP_ENV_VARS)


def parse_codex_jsonl(stdout_text: str) -> dict[str, Any]:
    """Parse `codex exec --json` JSONL events into session_id, response text, and error info."""
    session_id: Any = None
    messages: list[str] = []
    errors: list[str] = []
    num_turns = 0
    initialized = False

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
        ev_type = str(ev.get("type") or "")
        if ev_type in ("thread.started", "session.started"):
            initialized = True
            session_id = ev.get("thread_id") or ev.get("session_id") or session_id
        elif ev_type in ("turn.completed", "result"):
            initialized = True
            if ev_type == "turn.completed":
                num_turns += 1
        elif ev_type in ("turn.failed", "error"):
            err = ev.get("error")
            if isinstance(err, dict):
                errors.append(str(err.get("message") or err))
            elif err:
                errors.append(str(err))
            elif ev.get("message"):
                errors.append(str(ev["message"]))
        elif ev_type == "item.completed":
            item = ev.get("item")
            if isinstance(item, dict) and item.get("type") in ("agent_message", "assistant_message", "message"):
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    messages.append(txt)
                else:
                    content = item.get("content")
                    if isinstance(content, list):
                        for blk in content:
                            if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                                messages.append(blk["text"])
        if not session_id and ev.get("thread_id"):
            session_id = ev["thread_id"]
        if not session_id and ev.get("session_id"):
            session_id = ev["session_id"]

    return {
        "session_id": session_id,
        "response_text": "\n".join(messages),
        "errors": errors,
        "num_turns": num_turns or (1 if messages else 0),
        "initialized": initialized,
    }


class CodexAdapter(BackendAdapter):
    name = "codex"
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
        # Empty model lets Codex use the user's configured default without guessing/downgrading.
        return (model or "default"), effort

    def build_argv(
        self,
        *,
        binary: str,
        cwd: Path,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
        last_message_path: Path | None = None,
    ) -> list[str]:
        if resume_session_id:
            valid_resume = validate_session_id(resume_session_id)
            if valid_resume is None:
                raise RelayError(
                    "codex_session_invalid",
                    f"Invalid Codex resume session ID: {resume_session_id!r}",
                    details={"native_session_id": None, "resumable": False},
                )
            resume_session_id = valid_resume
        sandbox = ROLE_SANDBOX.get(role, "read-only")
        if resume_session_id:
            argv = [
                binary,
                "exec",
                "resume",
                "--json",
                "--skip-git-repo-check",
                "-c",
                f'sandbox_mode="{sandbox}"',
            ]
            if model and model != "default":
                argv += ["-m", model]
            if effort:
                argv += ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
            argv += [resume_session_id, "-"]
            return argv

        argv = [
            binary,
            "exec",
            "--json",
            "--skip-git-repo-check",
            "-s",
            sandbox,
            "-C",
            str(cwd.resolve()),
        ]
        if last_message_path is not None:
            argv += ["-o", str(last_message_path)]
        if model and model != "default":
            argv += ["-m", model]
        if effort:
            argv += ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
        argv.append("-")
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
        last_msg_path = None if resume_session_id else (round_dir / "codex_last_message.md")
        argv = self.build_argv(
            binary=exe,
            cwd=cwd,
            role=role,
            model=model,
            effort=effort,
            resume_session_id=resume_session_id,
            last_message_path=last_msg_path,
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
        parsed = parse_codex_jsonl(out.stdout)
        resumable_sid = resolve_resumable_sid(
            parsed["session_id"],
            initialized=parsed["initialized"],
            resume_session_id=resume_session_id,
        )
        if out.timed_out:
            raise RelayError(
                "codex_timeout",
                f"codex exec timed out after {timeout}s",
                details={"native_session_id": resumable_sid, "resumable": bool(resumable_sid)},
            )

        response_text = parsed["response_text"]
        if not response_text and last_msg_path and last_msg_path.is_file():
            response_text = last_msg_path.read_text(encoding="utf-8", errors="replace").strip()

        if out.exit_code != 0:
            detail = "; ".join(parsed["errors"]) or out.stderr or response_text
            raise RelayError(
                "codex_nonzero_exit",
                f"codex exited {out.exit_code}: {detail[:400]}",
                details={
                    "exit_code": out.exit_code,
                    "errors": parsed["errors"],
                    "native_session_id": resumable_sid,
                    "resumable": bool(resumable_sid),
                },
            )
        if parsed["errors"]:
            raise RelayError(
                "codex_error",
                f"codex reported errors: {'; '.join(parsed['errors'])[:400]}",
                details={
                    "errors": parsed["errors"],
                    "native_session_id": resumable_sid,
                    "resumable": bool(resumable_sid),
                },
            )

        raw_sid = parsed["session_id"]
        valid_sid = validate_session_id(raw_sid)
        if raw_sid:
            if valid_sid is None:
                raise RelayError(
                    "codex_session_invalid",
                    f"Codex returned an invalid session ID: {raw_sid!r}",
                    details={"native_session_id": None, "resumable": False},
                )
            if resume_session_id and valid_sid != resume_session_id:
                raise RelayError(
                    "codex_session_mismatch",
                    f"Expected resumed session {resume_session_id}, got {valid_sid}",
                    details={"native_session_id": None, "resumable": False},
                )

        sid = valid_sid or resume_session_id
        warnings: list[str] = []
        if not sid:
            warnings.append("Codex JSONL output did not contain a thread_id/session_id; multi-turn resume unavailable.")

        return RoundResult(
            backend=self.name,
            model=model,
            effort=effort,
            role=role,
            native_session_id=sid,
            response_text=response_text,
            exit_code=out.exit_code,
            duration_ms=out.duration_ms,
            num_turns=parsed["num_turns"],
            warnings=warnings,
            raw_meta={"sandbox": ROLE_SANDBOX.get(role, "read-only")},
        )
