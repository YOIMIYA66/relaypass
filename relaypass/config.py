"""Project-local (.relaypass.toml) and global (~/.config/relaypass/config.toml) profile loader.

Uses Python 3.11+ stdlib `tomllib` (zero third-party dependencies).
Precedence (lowest to highest):
  built-in defaults < global [defaults] < global [profiles.<name>]
                    < repo [defaults]   < repo [profiles.<name>]
                    < RELAYPASS_MAX_CONCURRENT environment override
                    < explicit CLI arguments
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

from .core import DEFAULT_MAX_CONCURRENT, DEFAULT_TIMEOUT_SECONDS, RelayError
from .policy_worktree import VALID_WORKTREE_MODES

SCALAR_KEYS = frozenset({
    "backend",
    "model",
    "effort",
    "reviewer_backend",
    "reviewer_model",
    "reviewer_effort",
    "forbid_commit",
    "allow_opaque",
    "allow_non_git",
    "enforce_verify",
    "review",
    "worktree",
    "worktree_mode",
    "protect_default_branch",
    "quiet",
    "max_fix_rounds",
    "max_concurrent",
    "timeout",
    "max_output_tokens",
    "max_model_request_retries",
    "max_files_changed",
    "max_diff_lines",
    "block_secrets",
    "state_dir",
})

LIST_KEYS = frozenset({"allow", "deny", "audit_logs", "verify_cmds"})

BOOL_KEYS = frozenset({
    "forbid_commit",
    "allow_opaque",
    "allow_non_git",
    "enforce_verify",
    "review",
    "worktree",
    "protect_default_branch",
    "quiet",
    "block_secrets",
})
WORKTREE_MODE_KEYS = frozenset({"worktree_mode"})
INT_KEYS = frozenset({
    "max_fix_rounds",
    "max_concurrent",
    "timeout",
    "max_output_tokens",
    "max_model_request_retries",
    "max_files_changed",
    "max_diff_lines",
})
STR_KEYS = frozenset({"backend", "model", "effort", "reviewer_backend", "reviewer_model", "reviewer_effort", "state_dir"})

KEY_ALIASES: dict[str, str] = {
    "audit_log_unchanged": "audit_logs",
    "verify_cmd": "verify_cmds",
    "allow_globs": "allow",
    "deny_globs": "deny",
}

BUILTIN_DEFAULTS: dict[str, Any] = {
    "backend": None,
    "model": None,
    "effort": None,
    "reviewer_backend": None,
    "reviewer_model": None,
    "reviewer_effort": None,
    "allow": [],
    "deny": [],
    "audit_logs": [],
    "verify_cmds": [],
    "forbid_commit": True,
    "allow_opaque": False,
    "allow_non_git": False,
    "enforce_verify": False,
    "review": True,
    "worktree": False,
    "worktree_mode": None,
    "protect_default_branch": False,
    "quiet": False,
    "max_fix_rounds": 1,
    "max_concurrent": DEFAULT_MAX_CONCURRENT,
    "timeout": DEFAULT_TIMEOUT_SECONDS,
    "max_output_tokens": None,
    "max_model_request_retries": None,
    "max_files_changed": None,
    "max_diff_lines": None,
    "block_secrets": False,
    "state_dir": None,
}


def default_global_config_path() -> Path:
    env = os.environ.get("RELAYPASS_CONFIG")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".config" / "relaypass" / "config.toml").resolve()


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RelayError("config_parse_error", f"Failed to parse config file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RelayError("config_parse_error", f"Config file {path} must contain a TOML table")
    return data


def _dedupe_list(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _normalize_section(raw: dict[str, Any], *, source: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    seen: dict[str, str] = {}
    for k, v in raw.items():
        key = KEY_ALIASES.get(k, k)
        canonical = "forbid_commit" if key == "allow_commit" else key
        if canonical in seen:
            raise RelayError(
                "config_duplicate_key",
                f"Config keys {seen[canonical]!r} and {k!r} in {source} both set {canonical!r}",
            )
        seen[canonical] = k
        if key in SCALAR_KEYS:
            if key in BOOL_KEYS:
                if not isinstance(v, bool):
                    raise RelayError("config_invalid_type", f"Config key {k!r} in {source} must be a boolean (true/false)")
            elif key in INT_KEYS:
                minimum = 0 if key in ("max_fix_rounds", "max_model_request_retries") else 1
                if isinstance(v, bool) or not isinstance(v, int) or v < minimum:
                    raise RelayError(
                        "config_invalid_type",
                        f"Config key {k!r} in {source} must be an integer >= {minimum}",
                    )
            elif key in STR_KEYS:
                if not isinstance(v, str):
                    raise RelayError("config_invalid_type", f"Config key {k!r} in {source} must be a string")
            elif key in WORKTREE_MODE_KEYS:
                if not isinstance(v, str) or v not in VALID_WORKTREE_MODES:
                    raise RelayError(
                        "config_invalid_type",
                        f"Config key {k!r} in {source} must be one of {', '.join(VALID_WORKTREE_MODES)}",
                    )
            out[key] = v
        elif key in LIST_KEYS:
            if isinstance(v, str):
                out[key] = [v]
            elif isinstance(v, list):
                if not all(isinstance(x, str) for x in v):
                    raise RelayError(
                        "config_invalid_type", f"Config key {k!r} in {source} must contain only strings"
                    )
                out[key] = list(v)
            else:
                raise RelayError("config_invalid_type", f"Config key {k!r} in {source} must be a list of strings")
        elif key == "allow_commit":
            if not isinstance(v, bool):
                raise RelayError("config_invalid_type", f"Config key {k!r} in {source} must be a boolean (true/false)")
            out["forbid_commit"] = not v
        else:
            raise RelayError("config_unknown_key", f"Unknown config key {k!r} in {source}")
    return out


def _apply_layer(merged: dict[str, Any], layer: dict[str, Any]) -> None:
    for k, v in layer.items():
        if k in ("deny", "audit_logs"):
            # Security-restrictive lists union across layers so narrower profiles never drop protections.
            merged[k] = _dedupe_list(list(merged.get(k) or []) + list(v))
        elif k in ("allow", "verify_cmds"):
            merged[k] = _dedupe_list(list(v))
        else:
            merged[k] = v


def resolve_config(
    *,
    cwd: Path | None = None,
    profile: str | None = None,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Load and merge global + repo-local TOML configuration and return resolved settings + metadata."""
    merged: dict[str, Any] = {
        k: (list(v) if isinstance(v, list) else v) for k, v in BUILTIN_DEFAULTS.items()
    }
    loaded_files: list[str] = []
    available_profiles: set[str] = set()
    profile_found = False

    candidates: list[Path] = []
    if config_path is not None:
        cp = config_path.expanduser().resolve()
        if not cp.is_file():
            raise RelayError("config_not_found", f"Explicit --config file not found: {cp}")
        candidates.append(cp)
    else:
        gpath = default_global_config_path()
        if os.environ.get("RELAYPASS_CONFIG") and not gpath.is_file():
            raise RelayError("config_not_found", f"RELAYPASS_CONFIG file not found: {gpath}")
        if gpath.is_file():
            candidates.append(gpath)
        if cwd is not None:
            rpath = (cwd.resolve() / ".relaypass.toml")
            if rpath.is_file() and rpath != gpath:
                candidates.append(rpath)

    for path in candidates:
        data = _load_toml(path)
        loaded_files.append(str(path))
        unknown = sorted(set(data) - {"defaults", "profiles"})
        if unknown:
            raise RelayError(
                "config_unknown_key",
                f"Unknown top-level config key(s) in {path}: {', '.join(unknown)} (expected 'defaults' or 'profiles')",
            )
        defaults_sec = data.get("defaults")
        if defaults_sec is not None:
            if not isinstance(defaults_sec, dict):
                raise RelayError("config_invalid_type", f"[defaults] in {path} must be a TOML table")
            _apply_layer(merged, _normalize_section(defaults_sec, source=f"{path}[defaults]"))
        profiles_sec = data.get("profiles")
        if profiles_sec is not None:
            if not isinstance(profiles_sec, dict):
                raise RelayError("config_invalid_type", f"[profiles] in {path} must be a TOML table")
            for pname, psec in profiles_sec.items():
                if not isinstance(psec, dict):
                    raise RelayError("config_invalid_type", f"Profile {pname!r} in {path} must be a TOML table")
                available_profiles.add(str(pname))
            if profile and profile in profiles_sec:
                _apply_layer(
                    merged,
                    _normalize_section(profiles_sec[profile], source=f"{path}[profiles.{profile}]"),
                )
                profile_found = True

    if profile and not profile_found:
        avail = ", ".join(sorted(available_profiles)) or "(none)"
        raise RelayError(
            "profile_not_found",
            f"Profile {profile!r} not found in loaded config files (available: {avail})",
        )

    if os.environ.get("RELAYPASS_MAX_CONCURRENT", "").strip():
        from .store import default_max_concurrent

        merged["max_concurrent"] = default_max_concurrent()

    return {
        "profile": profile,
        "loaded_files": loaded_files,
        "available_profiles": sorted(available_profiles),
        "resolved": merged,
    }


def merge_cli_overrides(resolved: dict[str, Any], cli_values: dict[str, Any]) -> dict[str, Any]:
    """Overlay explicit CLI flags onto resolved TOML config."""
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in resolved.items()}
    for k, v in cli_values.items():
        if v is None:
            continue
        if k in ("deny", "audit_logs"):
            if v:
                out[k] = _dedupe_list(list(out.get(k) or []) + list(v))
        elif k in ("allow", "verify_cmds"):
            if v:
                out[k] = _dedupe_list(list(v))
        else:
            out[k] = v
    return out
