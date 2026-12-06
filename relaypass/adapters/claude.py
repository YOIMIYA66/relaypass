"""Claude Code CLI (`claude -p --output-format json`) backend adapter."""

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

ROLE_POLICY: dict[str, tuple[str, list[str], list[str]]] = {
    # (permission_mode, allowed_tools, disallowed_tools)
    "worker": ("acceptEdits", ["Read", "Glob", "Grep", "Edit", "Write", "Bash"], []),
    "reviewer": ("dontAsk", ["Read", "Glob", "Grep", "Bash"], ["Edit", "Write"]),
    "readonly": ("dontAsk", ["Read", "Glob", "Grep"], ["Edit", "Write", "Bash"]),
}

STRIP_ENV_VARS = frozenset({"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"})


def _resolve_binary(explicit: str | None = None) -> str:
    cand = explicit or shutil.which("claude")
    if not cand:
        raise RelayError("claude_missing", "claude CLI not found on PATH; pass --binary or add claude to PATH")
    return str(Path(cand).resolve())


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in STRIP_ENV_VARS}


def parse_claude_json(stdout_text: str) -> dict[str, Any]:
    """Parse `claude -p --output-format json` (single JSON) or stream-json JSONL output."""
    text = (stdout_text or "").strip()
    if not text:
        return {"session_id": None, "response_text": "", "is_error": True, "cost_usd": None, "num_turns": None}

    # Try single JSON object first (standard `--output-format json`).
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return {
                "session_id": obj.get("session_id"),
                "response_text": str(obj.get("result") or ""),
                "is_error": bool(obj.get("is_error", False)),
                "subtype": obj.get("subtype"),
                "cost_usd": float(obj["total_cost_usd"]) if isinstance(obj.get("total_cost_usd"), (int, float)) else None,
                "num_turns": obj.get("num_turns"),
            }
    except ValueError:
        pass

    # Fallback: JSONL lines (stream-json).
    session_id: str | None = None
    result_ev: dict[str, Any] = {}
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
            session_id = str(ev["session_id"])
        if ev.get("type") == "result":
            result_ev = ev

    cost = result_ev.get("total_cost_usd")
    return {
        "session_id": result_ev.get("session_id") or session_id,
        "response_text": str(result_ev.get("result") or ""),
        "is_error": bool(result_ev.get("is_error", not bool(result_ev))),
        "subtype": result_ev.get("subtype"),
        "cost_usd": float(cost) if isinstance(cost, (int, float)) else None,
        "num_turns": result_ev.get("num_turns"),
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
            sid = parsed["session_id"]
            raise RelayError(
                "claude_timeout",
                f"claude timed out after {timeout}s",
                details={"native_session_id": sid, "resumable": bool(sid)},
            )

        parsed = parse_claude_json(out.stdout)
        if out.exit_code != 0 or parsed["is_error"]:
            raise RelayError(
                "claude_failed",
                f"claude exited {out.exit_code}: {(out.stderr or parsed['response_text'])[:400]}",
                details={"exit_code": out.exit_code, "parsed": parsed},
            )

        sid = parsed["session_id"] or resume_session_id
        if resume_session_id and sid and sid != resume_session_id:
            raise RelayError(
                "claude_session_mismatch",
                f"Expected resumed session {resume_session_id}, got {sid}",
            )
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
