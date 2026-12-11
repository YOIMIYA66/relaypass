"""AWS Kiro CLI (`kiro-cli chat --no-interactive --output-format stream-json`) backend adapter."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..core import RelayError, RoundResult
from ..process import run_cli
from .base import BackendAdapter, resolve_resumable_sid, scrub_env
from ._stream import merge_text, parse_stream, read_jsonl, settle_session, text_of, validate_model, validate_resume

SUPPORTED_EFFORTS = ("low", "medium", "high", "xhigh", "max")
ROLES = ("worker", "reviewer", "readonly")
STRIP_ENV_VARS = frozenset({"KIRO_SESSION_ID", "KIRO_CONVERSATION_ID"})
INIT_EVENT_TYPES = frozenset({"init", "system", "session", "message", "assistant", "result", "final"})
ACP_EVENT_TYPES = frozenset({"runstarted", "metadata", "sessionupdate", "runfinished", "error", "runerror"})
ACP_INIT_EVENT_TYPES = frozenset({"runstarted", "metadata", "sessionupdate", "runfinished"})
TERMINAL_TYPES = frozenset({"result", "done"})
SESSION_KEYS = ("session_id", "sessionId", "conversation_id", "conversationId")
COST_KEYS = ("cost_usd", "total_cost_usd", "cost")
SKIPPED_ROLES = ("user", "tool", "system")
READONLY_TOOLS = "read,grep,glob,fs_read"


def _resolve_binary(explicit: str | None = None) -> str:
    cand = explicit or shutil.which("kiro-cli")
    if not cand:
        raise RelayError("kiro_missing", "kiro-cli not found on PATH; pass --binary or add kiro-cli to PATH")
    return str(Path(cand).resolve())


def _clean_env() -> dict[str, str]:
    return scrub_env(names=STRIP_ENV_VARS)


def _validate_role(role: str) -> str:
    if role not in ROLES:
        raise RelayError(
            "kiro_invalid_role",
            f"Invalid role {role!r} for --backend kiro (valid: {', '.join(ROLES)})",
        )
    return role


def _validate_model(model: str | None) -> str:
    return validate_model(model, "kiro")


def _validate_effort(effort: str | None) -> str | None:
    cand = effort.strip() if isinstance(effort, str) else effort
    if cand is None:
        return None
    if cand not in SUPPORTED_EFFORTS:
        raise RelayError(
            "kiro_unsupported_effort",
            f"Invalid effort {effort!r} for --backend kiro (valid: {', '.join(SUPPORTED_EFFORTS)}).",
        )
    return cand


def _acp_error(data: dict[str, Any], ev_type: str) -> str | None:
    status = data.get("status")
    bad_status = (
        ev_type == "runfinished"
        and "status" in data
        and str(status).strip().lower() not in ("", "success", "ok", "completed")
    )
    bad_error = ev_type == "runfinished" and data.get("error") not in (None, "", False)
    if ev_type not in ("error", "runerror") and not bad_status and not bad_error:
        return None
    err = data.get("error")
    if isinstance(err, dict):
        err = err.get("message") or err.get("detail") or (json.dumps(err, ensure_ascii=False) if err else None)
    for candidate in (err, data.get("message"), data.get("stopReason")):
        if candidate not in (None, "", False):
            return str(candidate)
    if bad_status:
        return f"kiro-cli finished with status={status}"
    return json.dumps(data, ensure_ascii=False)[:400]


def _merge_acp_events(events: list[dict[str, Any]], parsed: dict[str, Any]) -> None:
    deltas: list[str] = []
    final_text = ""
    credits = 0.0
    has_credits = False
    for ev in events:
        ev_type = str(ev.get("type") or "").lower()
        data = ev.get("data")
        if ev_type not in ACP_EVENT_TYPES or not isinstance(data, dict):
            continue
        if ev_type in ACP_INIT_EVENT_TYPES:
            parsed["initialized"] = True
        for key in SESSION_KEYS:
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                parsed["session_id"] = value.strip()
                break
        if ev_type == "sessionupdate":
            update = data.get("update")
            if isinstance(update, dict):
                kind = str(update.get("sessionUpdate") or "").lower()
                if kind in ("agent_message_chunk", "agent_message"):
                    delta = text_of(update.get("content"))
                    if delta:
                        deltas.append(delta)
        if ev_type == "runfinished":
            final = data.get("finalText")
            if isinstance(final, str) and final:
                final_text = final
        error = _acp_error(data, ev_type)
        if error:
            parsed["errors"].append(error)
        metering = data.get("meteringUsage")
        if isinstance(metering, list):
            for item in metering:
                value = item.get("value") if isinstance(item, dict) else None
                unit = str(item.get("unit") or "").lower() if isinstance(item, dict) else ""
                if unit in ("credit", "credits") and isinstance(value, (int, float)) and not isinstance(value, bool):
                    credits += float(value)
                    has_credits = True
        for key in ("turnDurationMs", "contextUsagePercentage"):
            value = data.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                parsed["usage"][key] = value
    acp_text = merge_text("".join(deltas), final_text)
    parsed["response_text"] = merge_text(parsed["response_text"], acp_text)
    parsed["credits"] = credits if has_credits else None


def parse_stream_json(stdout_text: str) -> dict[str, Any]:
    """Parse legacy and ACP `kiro-cli chat --output-format stream-json` JSONL events."""
    events, malformed, non_dict = read_jsonl(stdout_text)
    legacy = [
        ev for ev in events
        if str(ev.get("type") or "").lower() not in ACP_EVENT_TYPES or not isinstance(ev.get("data"), dict)
    ]
    parsed = parse_stream(
        "\n".join(json.dumps(ev, ensure_ascii=False) for ev in legacy),
        session_keys=SESSION_KEYS,
        terminal_types=TERMINAL_TYPES,
        init_event_types=INIT_EVENT_TYPES,
        nested_session=True,
    )
    parsed["malformed_lines"] = malformed + non_dict
    _merge_acp_events(events, parsed)
    return parsed


def _settle_session(raw_sid: str | None, resume_session_id: str | None, initialized: bool) -> tuple[str | None, list[str]]:
    return settle_session(raw_sid, resume_session_id, initialized, "kiro", "kiro-cli")


class KiroAdapter(BackendAdapter):
    name = "kiro"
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
        effort = _validate_effort(effort)
        resume_session_id = validate_resume(resume_session_id, "kiro", "kiro-cli")
        argv = [binary, "chat", "--no-interactive", "--output-format", "stream-json"]
        if role == "worker":
            argv.append("--trust-all-tools")
        else:
            # Read-only roles trust only non-mutating tools; never --trust-all-tools.
            argv += ["--trust-tools", READONLY_TOOLS]
        if resume_session_id is not None:
            # --resume-id targets an exact session; bare --resume would guess the latest one.
            argv += ["--resume-id", resume_session_id]
        if model != "default":
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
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
        effort = _validate_effort(effort)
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
                "kiro_timeout",
                f"kiro-cli timed out after {timeout}s",
                details={"native_session_id": resumable_sid, "resumable": bool(resumable_sid)},
            )
        if out.exit_code != 0:
            detail = "; ".join(parsed["errors"]) or out.stderr or parsed["response_text"]
            raise RelayError(
                "kiro_nonzero_exit",
                f"kiro-cli exited {out.exit_code}: {detail[:400]}",
                details={
                    "exit_code": out.exit_code,
                    "native_session_id": resumable_sid,
                    "resumable": bool(resumable_sid),
                },
            )
        if parsed["errors"]:
            raise RelayError(
                "kiro_error",
                f"kiro-cli reported errors: {'; '.join(parsed['errors'])[:400]}",
                details={"native_session_id": resumable_sid, "resumable": bool(resumable_sid)},
            )

        sid, warnings = _settle_session(parsed["session_id"], resume_session_id, parsed["initialized"])
        if parsed["malformed_lines"]:
            warnings.append(
                f"kiro-cli stdout contained {parsed['malformed_lines']} malformed JSON line(s); they were ignored."
            )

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
            credits=parsed.get("credits"),
            num_turns=parsed["num_turns"],
            warnings=warnings,
            raw_meta={"usage": parsed["usage"]},
        )
