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
from ..process import RunOutput as RunOutput, run_cli
from ._agy_parse import (
    _JSON_ENVELOPE_KEYS as _JSON_ENVELOPE_KEYS,
    ANSI_RE,
    CONVERSATION_ID_RE,
    FAILURE_STATUSES as FAILURE_STATUSES,
    SUCCESS_STATUS as SUCCESS_STATUS,
    USAGE_FIELDS as USAGE_FIELDS,
    _extract_raw_id as _extract_raw_id,
    _extract_usage as _extract_usage,
    _format_result as _format_result,
    _non_bool_float as _non_bool_float,
    _non_bool_int as _non_bool_int,
    _normalize_text_field as _normalize_text_field,
    _parse_models_tsv,
    _raise_round_error,
    _valid_conversation_id,
    encode_stream_user_message,
    parse_agy_output,
)
from ._stream import as_dict as as_dict, read_jsonl as read_jsonl
from .base import (
    BackendAdapter,
    is_real_number as is_real_number,
    resolve_resumable_sid,
    scrub_env,
    validate_session_id as validate_session_id,
)

EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
VALID_EFFORTS = frozenset(EFFORT_LEVELS)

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

        _raise_round_error(out, parsed, resumable_sid, timeout)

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
