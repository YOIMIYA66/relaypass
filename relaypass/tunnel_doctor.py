"""Local diagnostics with fixed messages. Never relay client output or exception details."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .core import RelayError


def _profile(d: Path) -> tuple[dict[str, Any], bool]:
    config: dict[str, Any] = {}
    try:
        path = d / "profile.json"
        if path.is_symlink() or not path.is_file():
            return config, False
        raw = json.loads(path.read_text("utf-8"))
        if not isinstance(raw, dict):
            return config, False
        config = raw
        name = config.get("profile")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name):
            return config, False
        yaml = d / "profiles" / f"{name}.yaml"
        if not yaml.is_file() or yaml.resolve() != yaml:
            return config, False
        with yaml.open("rb") as source:
            return config, bool(source.read(1))
    except (ValueError, OSError, RuntimeError):
        return config, False


def _flags(binary: str) -> list[str] | None:
    # Help does not need the control-plane credential or any proxy settings.
    env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "PATHEXT"}}
    missing = []
    try:
        for action, flags in (
            ("init", ("sample_mcp_stdio_local", "--profile-dir")),
            ("run", ("--profile-dir", "--health.url-file", "--mcp.stdio-send-initialized-notification")),
        ):
            proc = subprocess.run(
                [binary, action, "--help"], env=env, timeout=4, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
            )
            if proc.returncode:
                return None
            for flag in flags:
                if not re.search(r"(?<![\w.-])" + re.escape(flag) + r"(?![\w.-])", proc.stdout):
                    missing.append(f"{action} {flag}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return missing


def _has_key(profile: dict[str, Any], decrypt: Callable[..., bytes]) -> bool:
    key = profile.get("key")
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return False
    blob = profile.get("protected")
    if blob is None:
        return bool(os.environ.get(key, "").strip())
    try:
        return isinstance(blob, str) and bool(decrypt(base64.b64decode(blob, validate=True), decrypt=True))
    except (OSError, ValueError, RelayError):
        return False


def diagnose(
    d: Path, override: str | None, status: dict[str, Any], decrypt: Callable[..., bytes],
    detect_proxy: Callable[[], str | None],
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def check(name: str, result: str, hint: str, **info: Any) -> None:
        checks.append(dict(name=name, status=result, hint=hint, **info))

    profile, valid = _profile(d)
    check("profile", "pass" if valid else "fail", "Keep profile.json and its YAML together or repeat tunnel init.")
    candidate = override or profile.get("binary") or "tunnel-client"
    try:
        binary = shutil.which(candidate) if isinstance(candidate, str) else None
    except (ValueError, OSError):
        binary = None
    check("binary", "pass" if binary else "fail", "Install the client on PATH or specify --tunnel-bin.")
    if not binary:
        check("client_flags", "skip", "Resolve the binary check first.")
    else:
        missing = _flags(binary)
        if missing is None:
            check("client_flags", "fail", "Check that init --help and run --help succeed within four seconds.")
        elif missing:
            check("client_flags", "fail", "Use a compatible client. Missing help entries: " + ", ".join(missing))
        else:
            check("client_flags", "pass", "Required options found. Keep this client version pinned.")

    check("roots", "pass" if status["roots_valid"] else "fail",
          "Use tunnel roots to check directories and add-root to authorize a project.", count=len(status["roots"]))
    check("credentials", "pass" if _has_key(profile, decrypt) else "fail",
          "Check the supervisor environment or repeat --store-dpapi as the task user.")
    explicit = any(v.strip() for k, v in os.environ.items() if k.upper() in ("HTTP_PROXY", "HTTPS_PROXY"))
    source = "environment" if explicit else "system" if detect_proxy() else "none"
    check("proxy", "skip" if source == "none" else "pass",
          "If a proxy is required, check HTTP_PROXY or HTTPS_PROXY in the supervisor environment.", source=source)
    task = status["task"]
    if task not in ("Running", "Ready", "Disabled", "Queued", "unsupported", "unavailable"):
        task = "unknown"
    healthy = status["pid_alive"] and status["ready"] and (not profile.get("task") or task == "Running")
    check("health", "pass" if healthy else "fail",
          "Start the supervisor or run tunnel restart and check tunnel status.",
          pid_alive=status["pid_alive"], ready=status["ready"], task=task)
    return {"ok": all(row["status"] != "fail" for row in checks), "checks": checks}
