"""Antigravity CLI (`agy`) headless stream-json backend adapter."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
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

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
VALID_EFFORTS = frozenset(EFFORT_LEVELS)

USAGE_FIELDS: tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_tokens",
    "total_tokens",
)

SUCCESS_STATUS = "SUCCESS"
FAILURE_STATUSES = frozenset({
    "ERROR",
    "CANCELED",
    "INTERRUPTED",
    "INVALID",
    "WAITING",
    "RUNNING",
})

REQUIRED_FLAGS: tuple[str, ...] = (
    "input-format",
    "output-format",
    "model",
    "effort",
    "conversation",
    "mode",
    "disable-slash-commands",
    "print-timeout",
    "sandbox",
    "settings",
)

# Strip inherited nested Antigravity host/session env vars (case-insensitive on Windows)
# while preserving proxy, CA bundle, PATH, and user opt-in auth variables (e.g. AGY_ADC_AUTH, GEMINI_API_KEY).
STRIP_ENV_PREFIXES: tuple[str, ...] = ("ANTIGRAVITY_",)
STRIP_ENV_VARS = frozenset({"AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP"})

BASE_SETTINGS: dict[str, Any] = {
    "allowNonWorkspaceAccess": False,
    "artifactReviewPolicy": "always-proceed",
    "disableSlashCommands": True,
    "enableTerminalSandbox": True,
    "notifications": False,
    "showFeedbackSurvey": False,
    "showTips": False,
}

DENIED_NETWORK_AND_MCP: tuple[str, ...] = (
    "mcp(*)",
    "read_url(*)",
    "execute_url(*)",
)

# Literal prefix rules cover POSIX word-prefix matching; the whitespace-free RE2 rule covers
# Windows full-line exact matching (agy >= 1.5.8) without splitting tokens on spaces on POSIX.
DENIED_GIT_MUTATIONS: tuple[str, ...] = (
    "command(git commit)",
    "command(git push)",
    "command(git reset)",
    r"command(regex:git\s+(?:(?:(?:-C|-c)\s*(?:\"[^\"]*\"|'[^']*'|\S+)|--git-dir(?:=|\s+)(?:\"[^\"]*\"|'[^']*'|\S+)|--work-tree(?:=|\s+)(?:\"[^\"]*\"|'[^']*'|\S+)|--no-pager)\s+)*(commit|push|reset)(\s.*)?)",
)

# Precedence in agy's unified permission engine is Deny > Ask > Allow across all scopes.
# - worker uses `accept-edits` (not `auto`, because agy 1.5.25 `auto` allows outside-workspace
#   edits in VCS repos and outside-workspace reads, and degrades to `default` without an OS sandbox).
# - reviewer and readonly omit `--mode` and set `agentMode: ""` (official `default` mode) instead
#   of `--mode plan` so agy does not prepend `/plan` and interfere with RELAY_STATUS/REVIEW_VERDICT.
ROLE_POLICY: dict[str, dict[str, Any]] = {
    "worker": {
        "mode": "accept-edits",
        "agent_mode": "accept-edits",
        "tool_permission": "proceed-in-sandbox",
        "allow": ["command(*)"],
        "ask": [],
        "deny": [*DENIED_NETWORK_AND_MCP, *DENIED_GIT_MUTATIONS],
    },
    "reviewer": {
        "mode": None,
        "agent_mode": "",
        "tool_permission": "proceed-in-sandbox",
        "allow": ["command(*)"],
        "ask": [],
        "deny": ["write_file(*)", *DENIED_NETWORK_AND_MCP, *DENIED_GIT_MUTATIONS],
    },
    "readonly": {
        "mode": None,
        "agent_mode": "",
        "tool_permission": "request-review",
        "allow": [],
        "ask": [],
        "deny": ["write_file(*)", "command(*)", *DENIED_NETWORK_AND_MCP],
    },
}

_JSON_ENVELOPE_KEYS = frozenset({
    "conversation_id",
    "status",
    "response",
    "error",
    "duration_seconds",
    "num_turns",
    "usage",
})


def _resolve_binary(explicit: str | None = None) -> str:
    cand = explicit or shutil.which("agy")
    if not cand:
        raise RelayError("agy_missing", "agy CLI not found on PATH; pass --binary or add agy to PATH")
    return str(Path(cand).resolve())


def _clean_env() -> dict[str, str]:
    """Return process environment stripped of nested ANTIGRAVITY_* host session variables."""
    return scrub_env(names=STRIP_ENV_VARS, prefixes=STRIP_ENV_PREFIXES)


def _quick_call(binary: str, *args: str, fallback_stderr: bool = False) -> str:
    try:
        r = subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=_clean_env(),
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RelayError("agy_probe_failed", f"agy {' '.join(args)} failed: {exc}") from exc
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip()[:240]
        raise RelayError("agy_probe_failed", f"agy {' '.join(args)} exited {r.returncode}: {detail}")
    raw = r.stdout or ""
    if fallback_stderr and not raw.strip():
        raw = r.stderr or ""
    return ANSI_RE.sub("", raw).strip()


def _parse_models_tsv(stdout_text: str) -> tuple[list[str], dict[str, str]]:
    """Parse `agy models` TSV stdout (`<slug>\\t<Display Name>`) into (slugs, slug->label map)."""
    cleaned = ANSI_RE.sub("", stdout_text or "")
    slugs: list[str] = []
    seen: set[str] = set()
    labels: dict[str, str] = {}

    for raw in cleaned.splitlines():
        line = raw.strip()
        if not line:
            continue
        if "\t" in raw:
            left, right = raw.split("\t", 1)
            slug = left.strip()
            label = right.strip()
        else:
            parts = re.split(r"\s{2,}", line, maxsplit=1)
            slug = parts[0].strip()
            label = parts[1].strip() if len(parts) > 1 else ""
        if not slug or any(ch.isspace() for ch in slug):
            continue
        if slug.upper() in ("MODEL", "SLUG", "ID") and label.upper() in ("", "NAME", "DISPLAY NAME", "LABEL"):
            continue
        if slug in seen:
            continue
        seen.add(slug)
        slugs.append(slug)
        if label:
            labels[slug] = label
    return slugs, labels


def _valid_conversation_id(raw: Any) -> str | None:
    return validate_session_id(raw, pattern=CONVERSATION_ID_RE)


def _non_bool_float(value: Any) -> float | None:
    return float(value) if is_real_number(value) else None


def _non_bool_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _extract_usage(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for key in USAGE_FIELDS:
        val = _non_bool_int(raw.get(key))
        if val is not None:
            out[key] = val
    return out


def _normalize_text_field(raw: Any) -> str | None:
    if isinstance(raw, str):
        s = raw.strip()
        return s or None
    if raw is None or raw == "":
        return None
    return str(raw)


def _extract_raw_id(raw: Any) -> str | None:
    if isinstance(raw, str):
        s = raw.strip()
        return s or None
    return None


def build_role_settings(role: str) -> dict[str, Any]:
    """Build a session-scoped agy settings dict matching the official settings.json schema."""
    policy = ROLE_POLICY.get(role, ROLE_POLICY["readonly"])
    return {
        **BASE_SETTINGS,
        "agentMode": policy["agent_mode"],
        "toolPermission": policy["tool_permission"],
        "permissions": {
            "allow": list(policy["allow"]),
            "ask": list(policy["ask"]),
            "deny": list(policy["deny"]),
        },
    }


def write_round_settings(round_dir: Path, role: str) -> Path:
    """Write per-round `agy_settings.json` (never touches global `~/.gemini/antigravity-cli/settings.json`)."""
    round_dir.mkdir(parents=True, exist_ok=True)
    path = round_dir / "agy_settings.json"
    payload = json.dumps(build_role_settings(role), indent=2, ensure_ascii=False) + "\n"
    path.write_text(payload, encoding="utf-8", newline="\n")
    return path


def encode_stream_user_message(prompt: str) -> str:
    """Encode a single prompt as an `agy --input-format stream-json` NDJSON user event line."""
    return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"


def parse_agy_output(stdout_text: str) -> dict[str, Any]:
    """Parse `agy` `--output-format json` (single object) or `--output-format stream-json` (NDJSON)."""
    text = (stdout_text or "").strip()
    if not text:
        return {
            "format": "empty",
            "init_count": 0,
            "step_count": 0,
            "result_count": 0,
            "conversation_id": None,
            "session_id": None,
            "status": None,
            "response_text": "",
            "error": None,
            "finished_reason": None,
            "duration_seconds": None,
            "num_turns": None,
            "usage": {},
            "init_model": None,
            "init_cwd": None,
            "permission_mode": None,
            "offered_tools": [],
            "is_error": True,
        }

    # Try single JSON envelope (`--output-format json`), excluding single-line stream-json events.
    try:
        obj = json.loads(text)
    except ValueError:
        obj = None

    if isinstance(obj, dict) and "event" not in obj and (_JSON_ENVELOPE_KEYS & obj.keys()):
        cid = _extract_raw_id(obj.get("conversation_id"))
        status = _normalize_text_field(obj.get("status"))
        error = _normalize_text_field(obj.get("error"))
        finished_reason = _normalize_text_field(obj.get("finished_reason"))
        raw_resp = obj.get("response")
        response_text = raw_resp if isinstance(raw_resp, str) else ""
        is_error = status != SUCCESS_STATUS or bool(error) or bool(finished_reason)
        return {
            "format": "json",
            "init_count": 0,
            "step_count": 0,
            "result_count": 1,
            "conversation_id": cid,
            "session_id": cid,
            "status": status,
            "response_text": response_text,
            "error": error,
            "finished_reason": finished_reason,
            "duration_seconds": _non_bool_float(obj.get("duration_seconds")),
            "num_turns": _non_bool_int(obj.get("num_turns")),
            "usage": _extract_usage(obj.get("usage")),
            "init_model": None,
            "init_cwd": None,
            "permission_mode": None,
            "offered_tools": [],
            "is_error": is_error,
        }

    # Parse NDJSON stream (`--output-format stream-json`: init / step_update / result).
    init_events: list[dict[str, Any]] = []
    result_events: list[dict[str, Any]] = []
    step_count = 0
    conversation_id: str | None = None
    text_deltas: list[str] = []
    saw_event = False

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

        top_cid = _extract_raw_id(ev.get("conversation_id"))
        if top_cid:
            conversation_id = top_cid

        ev_name = ev.get("event")
        if ev_name == "init":
            saw_event = True
            payload = ev.get("init") if isinstance(ev.get("init"), dict) else {}
            init_events.append(payload)
            inner_cid = _extract_raw_id(payload.get("conversation_id"))
            if inner_cid:
                conversation_id = inner_cid
        elif ev_name == "step_update":
            saw_event = True
            step_count += 1
            payload = ev.get("step_update") if isinstance(ev.get("step_update"), dict) else {}
            inner_cid = _extract_raw_id(payload.get("conversation_id"))
            if inner_cid:
                conversation_id = inner_cid
            if payload.get("step_type") == "agent_response" and isinstance(payload.get("text_delta"), str):
                text_deltas.append(payload["text_delta"])
        elif ev_name == "result":
            saw_event = True
            payload = ev.get("result") if isinstance(ev.get("result"), dict) else ev
            result_events.append(payload)
            inner_cid = _extract_raw_id(payload.get("conversation_id"))
            if inner_cid:
                conversation_id = inner_cid

    init = init_events[-1] if init_events else {}
    res = result_events[-1] if result_events else {}
    res_cid = _extract_raw_id(res.get("conversation_id")) or conversation_id
    status = _normalize_text_field(res.get("status"))
    error = _normalize_text_field(res.get("error"))
    finished_reason = _normalize_text_field(res.get("finished_reason"))
    response_text = res["response"] if isinstance(res.get("response"), str) else "".join(text_deltas)
    raw_tools = init.get("tools")
    offered_tools = [t for t in raw_tools if isinstance(t, str)] if isinstance(raw_tools, list) else []
    is_error = (
        len(result_events) == 0
        or status != SUCCESS_STATUS
        or bool(error)
        or bool(finished_reason)
    )
    return {
        "format": "stream-json" if saw_event else "unknown",
        "init_count": len(init_events),
        "step_count": step_count,
        "result_count": len(result_events),
        "conversation_id": res_cid,
        "session_id": res_cid,
        "status": status,
        "response_text": response_text,
        "error": error,
        "finished_reason": finished_reason,
        "duration_seconds": _non_bool_float(res.get("duration_seconds")),
        "num_turns": _non_bool_int(res.get("num_turns")),
        "usage": _extract_usage(res.get("usage")),
        "init_model": _normalize_text_field(init.get("model")),
        "init_cwd": _normalize_text_field(init.get("cwd")),
        "permission_mode": _normalize_text_field(init.get("permission_mode")),
        "offered_tools": offered_tools,
        "is_error": is_error,
    }


class AgyAdapter(BackendAdapter):
    name = "agy"
    supports_resume = True

    def probe(self, *, binary: str | None = None) -> dict[str, Any]:
        try:
            exe = _resolve_binary(binary)
        except RelayError as exc:
            return {"backend": self.name, "available": False, "error": exc.message}
        try:
            with ThreadPoolExecutor(max_workers=3) as pool:
                calls = {"--version": True, "--help": True, "models": False}.items()
                raw_ver, help_txt, models_txt = pool.map(lambda call: _quick_call(exe, call[0], fallback_stderr=call[1]), calls)
            missing = sorted(set(REQUIRED_FLAGS) - set(re.findall(r"(?<![\w-])--([a-z][a-z0-9-]*)\b", help_txt)))
            slugs, labels = _parse_models_tsv(models_txt)
        except RelayError as exc:
            return {"backend": self.name, "available": False, "binary": exe, "error": exc.message}
        return {
            "backend": self.name,
            "available": not missing,
            "binary": exe,
            "version": raw_ver.splitlines()[0].strip() if raw_ver else "",
            "supports_resume": True,
            "missing_flags": missing,
            "models": slugs,
            "model_labels": labels,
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
        del role  # Model neutrality: never pick role-specific default models.
        norm_effort: str | None = None
        if effort is not None:
            cand_effort = effort.strip()
            if cand_effort:
                if cand_effort not in VALID_EFFORTS:
                    raise RelayError(
                        "agy_invalid_effort",
                        f"Invalid effort {effort!r} for --backend agy (valid: {', '.join(EFFORT_LEVELS)}).",
                    )
                norm_effort = cand_effort

        model_str = (model or "").strip()
        if not model_str:
            if allow_opaque:
                return "default", norm_effort
            raise RelayError(
                "agy_model_required",
                "Specify --model for --backend agy (run `relaypass probe --backend agy` "
                "to list concrete model slugs, or pass --allow-opaque).",
            )
        if model_str == "default":
            if allow_opaque:
                return "default", norm_effort
            raise RelayError(
                "agy_model_required",
                "Model 'default' is opaque for --backend agy; pass a concrete model slug from "
                "`relaypass probe --backend agy` or pass --allow-opaque.",
            )

        exe = _resolve_binary(binary)
        slugs, labels = _parse_models_tsv(_quick_call(exe, "models"))
        slug_set = set(slugs)
        if model_str in slug_set:
            return model_str, norm_effort

        label_to_slug: dict[str, str] = {}
        for slg, lbl in labels.items():
            label_to_slug.setdefault(lbl, slg)
        if model_str in label_to_slug:
            return label_to_slug[model_str], norm_effort

        if norm_effort and f"{model_str}-{norm_effort}" in slug_set:
            return f"{model_str}-{norm_effort}", norm_effort

        avail = ", ".join(slugs) if slugs else "(none)"
        raise RelayError(
            "agy_model_unavailable",
            f"Model {model_str!r} is not listed by this Antigravity CLI account (available: {avail})",
        )

    def build_argv(
        self,
        *,
        binary: str,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
        settings_path: Path | None = None,
        timeout: int | None = None,
        sandbox: bool = True,
    ) -> list[str]:
        if resume_session_id:
            valid_resume = _valid_conversation_id(resume_session_id)
            if valid_resume is None:
                raise RelayError(
                    "agy_session_invalid",
                    f"Invalid Antigravity resume conversation ID: {resume_session_id!r}",
                    details={"native_session_id": None, "resumable": False},
                )
            resume_session_id = valid_resume
        policy = ROLE_POLICY.get(role, ROLE_POLICY["readonly"])
        # Omit `-p`/`--print`: `--input-format stream-json` reads NDJSON prompts exclusively from stdin.
        argv = [
            binary,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
        ]
        if policy["mode"]:
            argv += ["--mode", policy["mode"]]
        if sandbox:
            argv.append("--sandbox")
        if settings_path is not None:
            argv += ["--settings", str(settings_path)]
        if timeout is not None and timeout > 0:
            argv += ["--print-timeout", f"{int(timeout)}s"]
        if model and model != "default":
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        if resume_session_id:
            argv += ["--conversation", resume_session_id]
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
        del extra_tools
        exe = _resolve_binary(binary)
        settings_path = write_round_settings(round_dir, role)
        argv = self.build_argv(
            binary=exe,
            role=role,
            model=model,
            effort=effort,
            resume_session_id=resume_session_id,
            settings_path=settings_path,
            timeout=timeout,
            sandbox=True,
        )
        out = run_cli(
            argv,
            cwd=cwd,
            stdin_text=encode_stream_user_message(prompt),
            env=_clean_env(),
            timeout=timeout,
            stdout_path=round_dir / "stdout.jsonl",
            stderr_path=round_dir / "stderr.log",
        )
        parsed = parse_agy_output(out.stdout)
        initialized = (
            parsed["init_count"] > 0
            or parsed["step_count"] > 0
            or bool(parsed.get("num_turns"))
        )
        valid_cid = _valid_conversation_id(parsed.get("conversation_id"))
        resumable_sid = resolve_resumable_sid(
            parsed.get("conversation_id"),
            initialized=initialized,
            resume_session_id=resume_session_id,
            pattern=CONVERSATION_ID_RE,
        )

        if out.timed_out:
            raise RelayError(
                "agy_timeout",
                f"agy timed out after {timeout}s",
                details={"native_session_id": resumable_sid, "resumable": bool(resumable_sid)},
            )

        if parsed["finished_reason"] == "print_timeout":
            detail = (parsed["error"] or out.stderr or "").strip()[:300]
            suffix = f": {detail}" if detail else ""
            raise RelayError(
                "agy_timeout",
                f"agy hit --print-timeout after {timeout}s{suffix}",
                details={
                    "exit_code": out.exit_code,
                    "parsed": parsed,
                    "native_session_id": resumable_sid,
                    "resumable": bool(resumable_sid),
                },
            )

        if out.exit_code != 0 or parsed["is_error"]:
            details = {
                "exit_code": out.exit_code,
                "parsed": parsed,
                "native_session_id": resumable_sid,
                "resumable": bool(resumable_sid),
            }
            error_detail = (parsed["error"] or out.stderr or parsed["response_text"] or "").strip()
            if out.exit_code != 0:
                raise RelayError(
                    "agy_nonzero_exit",
                    f"agy exited {out.exit_code}: {error_detail[:400]}",
                    details=details,
                )
            reason_bits = [f"status={parsed['status']!r}"]
            if parsed["finished_reason"]:
                reason_bits.append(f"finished_reason={parsed['finished_reason']!r}")
            suffix = f": {error_detail[:400]}" if error_detail else ""
            raise RelayError(
                "agy_result_invalid",
                f"agy did not emit a clean SUCCESS result ({', '.join(reason_bits)}){suffix}",
                details=details,
            )

        raw_cid = parsed.get("conversation_id")
        if resume_session_id and raw_cid and raw_cid != resume_session_id:
            raise RelayError(
                "agy_session_mismatch",
                f"Expected resumed conversation {resume_session_id}, got {raw_cid}",
                details={"native_session_id": None, "resumable": False},
            )

        warnings: list[str] = []
        if raw_cid and not valid_cid:
            warnings.append(f"Unexpected Antigravity conversation_id format: {raw_cid!r}")
        sid = valid_cid or resume_session_id
        if not valid_cid and resume_session_id:
            warnings.append("agy output omitted a valid conversation_id on resume; kept prior session ID.")
        elif not sid:
            warnings.append("agy output did not contain a valid conversation_id; resume unavailable.")

        policy = ROLE_POLICY.get(role, ROLE_POLICY["readonly"])
        native_keys = [parsed["init_model"]] if parsed["init_model"] else []

        return RoundResult(
            backend=self.name,
            model=model,
            effort=effort,
            role=role,
            native_session_id=sid,
            response_text=parsed["response_text"],
            exit_code=out.exit_code,
            duration_ms=out.duration_ms,
            num_turns=parsed["num_turns"],
            native_model_keys=native_keys,
            warnings=warnings,
            raw_meta={
                "format": parsed["format"],
                "status": parsed["status"],
                "duration_seconds": parsed["duration_seconds"],
                "usage": parsed["usage"],
                "init_model": parsed["init_model"],
                "init_cwd": parsed["init_cwd"],
                "permission_mode": parsed["permission_mode"],
                "offered_tools": parsed["offered_tools"],
                "mode": policy["mode"] or "default",
                "settings_path": str(settings_path),
            },
        )
