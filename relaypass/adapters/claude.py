"""Claude Code CLI (`claude -p --output-format json`) backend adapter."""

from __future__ import annotations

import json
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

GIT_PUSH_DENIALS = [
    "Bash(git push:*)",
    "Bash(git -C:*)",
    "Bash(git -c:*)",
    "Bash(git --git-dir:*)",
    "Bash(git --work-tree:*)",
    "Bash(git --no-pager:*)",
]
ROLE_POLICY: dict[str, tuple[str, list[str], list[str]]] = {
    # (permission_mode, allowed_tools, disallowed_tools)
    "worker": ("acceptEdits", ["Read", "Glob", "Grep", "Edit", "Write", "Bash"], GIT_PUSH_DENIALS),
    "reviewer": ("dontAsk", ["Read", "Glob", "Grep", "Bash"], ["Edit", "Write", *GIT_PUSH_DENIALS]),
    "readonly": ("dontAsk", ["Read", "Glob", "Grep"], ["Edit", "Write", "Bash"]),
}

STRIP_ENV_VARS = frozenset({"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"})


def _resolve_binary(explicit: str | None = None) -> str:
    cand = explicit or shutil.which("claude")
    if not cand:
        raise RelayError("claude_missing", "claude CLI not found on PATH; pass --binary or add claude to PATH")
    return str(Path(cand).resolve())


def _clean_env() -> dict[str, str]:
    return scrub_env(names=STRIP_ENV_VARS)


def parse_claude_json(stdout_text: str) -> dict[str, Any]:
    """Parse `claude -p --output-format json` (single JSON) or stream-json JSONL output."""
    text = (stdout_text or "").strip()
    if not text:
        return {
            "session_id": None,
            "response_text": "",
            "is_error": True,
            "cost_usd": None,
            "num_turns": None,
            "initialized": False,
        }

    # Try single JSON object first (standard `--output-format json`).
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            is_error = bool(obj.get("is_error", False))
            return {
                "session_id": obj.get("session_id"),
                "response_text": str(obj.get("result") or ""),
                "is_error": is_error,
                "subtype": obj.get("subtype"),
                "cost_usd": float(obj["total_cost_usd"]) if is_real_number(obj.get("total_cost_usd")) else None,
                "num_turns": obj.get("num_turns"),
                "initialized": obj.get("type") in ("system", "init") or ("result" in obj and not is_error),
            }
    except ValueError:
        pass

    # Fallback: JSONL lines (stream-json).
    session_id: Any = None
    result_ev: dict[str, Any] = {}
    initialized = False
    for raw in text.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("session_id"):
            session_id = ev["session_id"]
        ev_type = ev.get("type")
        if ev_type in ("system", "init"):
            initialized = True
        if ev_type == "result":
            result_ev = ev
            if not ev.get("is_error", False):
                initialized = True

    cost = result_ev.get("total_cost_usd")
    cost_usd = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
    return {
        "session_id": result_ev.get("session_id") or session_id,
        "response_text": str(result_ev.get("result") or ""),
        "is_error": bool(result_ev.get("is_error", not bool(result_ev))),
        "subtype": result_ev.get("subtype"),
        "cost_usd": cost_usd,
        "num_turns": result_ev.get("num_turns"),
        "initialized": initialized,
    }


class ClaudeAdapter(BackendAdapter):
    name = "claude"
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
        return (model or "default"), effort

    def build_argv(
        self,
        *,
        binary: str,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
        extra_tools: list[str] | None = None,
    ) -> list[str]:
        if resume_session_id:
            valid_resume = validate_session_id(resume_session_id)
            if valid_resume is None:
                raise RelayError(
                    "claude_session_invalid",
                    f"Invalid Claude resume session ID: {resume_session_id!r}",
                    details={"native_session_id": None, "resumable": False},
                )
            resume_session_id = valid_resume
        perm_mode, allow_t, deny_t = ROLE_POLICY.get(role, ROLE_POLICY["readonly"])
        tools = list(extra_tools) if extra_tools else list(allow_t)
        argv = [
            binary,
            "-p",
            "--output-format",
            "json",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--permission-mode",
            perm_mode,
            "--tools",
            ",".join(tools),
        ]
        if deny_t:
            argv += ["--disallowed-tools", ",".join(deny_t)]
        if model and model != "default":
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        if resume_session_id:
            argv += ["--resume", resume_session_id]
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
            extra_tools=extra_tools,
        )
        out = run_cli(
            argv,
            cwd=cwd,
            stdin_text=prompt,
            env=_clean_env(),
            timeout=timeout,
            stdout_path=round_dir / "stdout.json",
            stderr_path=round_dir / "stderr.log",
        )
        if out.timed_out:
            parsed = parse_claude_json(out.stdout)
            sid = resolve_resumable_sid(
                parsed["session_id"],
                initialized=parsed["initialized"],
                resume_session_id=resume_session_id,
            )
            raise RelayError(
                "claude_timeout",
                f"claude timed out after {timeout}s",
                details={"native_session_id": sid, "resumable": bool(sid)},
            )

        parsed = parse_claude_json(out.stdout)
        if out.exit_code != 0 or parsed["is_error"]:
            sid = resolve_resumable_sid(
                parsed["session_id"],
                initialized=parsed["initialized"],
                resume_session_id=resume_session_id,
            )
            raise RelayError(
                "claude_failed",
                f"claude exited {out.exit_code}: {(out.stderr or parsed['response_text'])[:400]}",
                details={
                    "exit_code": out.exit_code,
                    "parsed": parsed,
                    "native_session_id": sid,
                    "resumable": bool(sid),
                },
            )

        raw_sid = parsed["session_id"]
        valid_sid = validate_session_id(raw_sid)
        if raw_sid:
            if valid_sid is None:
                raise RelayError(
                    "claude_session_invalid",
                    f"Claude returned an invalid session ID: {raw_sid!r}",
                    details={"native_session_id": None, "resumable": False},
                )
            if resume_session_id and valid_sid != resume_session_id:
                raise RelayError(
                    "claude_session_mismatch",
                    f"Expected resumed session {resume_session_id}, got {valid_sid}",
                    details={"native_session_id": None, "resumable": False},
                )
        sid = valid_sid or resume_session_id
        warnings: list[str] = []
        if not sid:
            warnings.append("Claude JSON output did not contain a session_id; resume unavailable.")

        return RoundResult(
            backend=self.name,
            model=model,
            effort=effort,
            role=role,
            native_session_id=sid,
            response_text=parsed["response_text"],
            exit_code=out.exit_code,
            duration_ms=out.duration_ms,
            cost_usd=parsed["cost_usd"],
            num_turns=parsed["num_turns"],
            warnings=warnings,
            raw_meta={"subtype": parsed.get("subtype")},
        )
