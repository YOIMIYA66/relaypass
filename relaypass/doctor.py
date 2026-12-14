"""One-shot runtime, Git, state, and backend diagnostics."""

from __future__ import annotations

import contextlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import __version__
from .core import RelayError, utc_now
from .doctor_fix import remediate_state, slot_is_live
from .mcp_policy import McpPolicy, audit_mcp_policy
from .probe_cache import probe_backends_cached
from .process import file_lock
from .process import pid_alive as pid_alive
from .runner import probe_backends
from .store import JobStore


def _git_command(binary: str, cwd: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            [binary, *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _inspect_git(cwd: Path | None) -> dict[str, Any]:
    target = (cwd or Path.cwd()).resolve()
    binary = shutil.which("git")
    result: dict[str, Any] = {
        "available": binary is not None,
        "binary": binary,
        "version": None,
        "cwd": str(target),
        "is_git_repo": False,
        "has_head_commit": False,
    }
    if binary is None:
        return result
    version = _git_command(binary, target, "--version")
    if version is not None and version.returncode == 0 and version.stdout.strip():
        result["version"] = version.stdout.splitlines()[0].strip()
    repo = _git_command(binary, target, "rev-parse", "--is-inside-work-tree")
    result["is_git_repo"] = bool(
        repo is not None and repo.returncode == 0 and repo.stdout.strip() == "true"
    )
    if result["is_git_repo"]:
        head = _git_command(binary, target, "rev-parse", "--verify", "-q", "HEAD")
        result["has_head_commit"] = head is not None and head.returncode == 0
    return result


def _state_writable(root: Path) -> bool:
    if not root.is_dir():
        return False
    probe: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".relaypass-doctor-", dir=root, delete=False) as stream:
            probe = Path(stream.name)
            stream.write(b"")
        return True
    except OSError:
        return False
    finally:
        if probe is not None:
            with contextlib.suppress(OSError):
                probe.unlink()


def _lock_status(lock_path: Path) -> tuple[bool, str | None]:
    if not lock_path.parent.is_dir():
        return False, "state directory does not exist"
    try:
        with file_lock(lock_path, timeout=2.0):
            pass
        return True, None
    except (OSError, RelayError) as exc:
        return False, str(exc)


def _active_summary(path: Path) -> tuple[bool, int, int, str | None]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True, 0, 0, None
    except (OSError, ValueError) as exc:
        return False, 0, 0, str(exc)
    if not isinstance(raw, dict):
        return False, 0, 0, "active.json must contain a JSON object"
    live = sum(slot_is_live(slot) for slot in raw.values())
    return True, live, len(raw) - live, None


def _disk_usage(jobs_dir: Path) -> tuple[int, int]:
    job_count = 0
    try:
        entries = list(jobs_dir.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        try:
            if not stat.S_ISLNK(os.lstat(entry).st_mode):
                job_count += 1
        except OSError:
            continue
    total_bytes = 0
    for root, _dirs, files in os.walk(jobs_dir, followlinks=False):
        for name in files:
            try:
                info = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            if not stat.S_ISLNK(info.st_mode):
                total_bytes += info.st_size
    return job_count, total_bytes


def _inspect_state(store: JobStore) -> dict[str, Any]:
    lock_healthy, lock_error = _lock_status(store.lock_path)
    active_valid, active_count, stale_count, active_error = _active_summary(store.active_path)
    job_count, total_bytes = _disk_usage(store.jobs_dir)
    stale_running = (
        store.reconcile_stale_jobs(persist=False)["reconciled_count"] if store.jobs_dir.is_dir() else 0
    )
    return {
        "state_dir": str(store.root),
        "exists": store.root.is_dir(),
        "writable": _state_writable(store.root),
        "lock_healthy": lock_healthy,
        "lock_error": lock_error,
        "active_json_valid": active_valid,
        "active_error": active_error,
        "active_count": active_count,
        "stale_slot_count": stale_count,
        "stale_running_count": stale_running,
        "job_count": job_count,
        "total_bytes": total_bytes,
    }


def _inspect_backends(
    names: list[str] | None,
    binaries: dict[str, str] | None,
    *,
    cache_path: Path | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    details = probe_backends_cached(
        names=names, binaries=binaries, cache_path=cache_path, use_cache=use_cache, probe_fn=probe_backends
    )["backends"]
    available_names = [name for name, detail in details.items() if detail.get("available") is True]
    return {
        "available_count": len(available_names),
        "total_count": len(details),
        "available_names": available_names,
        "details": details,
    }


def _build_checks(
    runtime: dict[str, Any],
    git: dict[str, Any],
    state: dict[str, Any],
    backends: dict[str, Any],
    stale_job_threshold: int,
    large_state_mb: float,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    python_ok = sys.version_info[:2] >= (3, 11)
    add("python_version", "pass" if python_ok else "fail", f"Python {runtime['python_version']}; 3.11+ required.")
    add(
        "git_binary",
        "pass" if git["available"] else "warn",
        f"Git found at {git['binary']}." if git["available"] else "Git is not on PATH; --allow-non-git remains available.",
    )
    workspace_ok = git["is_git_repo"] and git["has_head_commit"]
    workspace_detail = "Git work tree has a HEAD commit; --worktree is ready."
    if git["is_git_repo"] and not git["has_head_commit"]:
        workspace_detail = "Git repository has no HEAD commit; --worktree requires an initial commit."
    elif not git["is_git_repo"]:
        workspace_detail = "Target directory is not a Git work tree; use --allow-non-git for non-git workflows."
    add("git_workspace", "pass" if workspace_ok else "warn", workspace_detail)
    add(
        "state_dir_writable",
        "pass" if state["writable"] else "fail",
        f"State directory {state['state_dir']} is writable." if state["writable"] else "State directory is not writable.",
    )
    add(
        "state_lock",
        "pass" if state["lock_healthy"] else "fail",
        "State lock acquired cleanly." if state["lock_healthy"] else f"State lock failed: {state['lock_error']}",
    )
    if not state["active_json_valid"]:
        add("active_slots", "fail", f"active.json is invalid: {state['active_error']}")
    elif state["stale_slot_count"]:
        add("active_slots", "warn", f"Found {state['stale_slot_count']} stale active slot(s).")
    else:
        add("active_slots", "pass", f"Found {state['active_count']} live active slot(s).")
    if state.get("stale_running_count"):
        add(
            "stale_running_jobs",
            "warn",
            f"Found {state['stale_running_count']} stale running/cancelling job record(s) with no live runner.",
        )
    disk_warn = state["job_count"] > stale_job_threshold or state["total_bytes"] > large_state_mb * 1024 * 1024
    mib = state["total_bytes"] / (1024 * 1024)
    add(
        "state_disk_usage",
        "warn" if disk_warn else "pass",
        f"State contains {state['job_count']} job entries using {mib:.2f} MiB.",
    )
    add(
        "backends",
        "pass" if backends["available_count"] >= 1 else "warn",
        f"{backends['available_count']} of {backends['total_count']} probed backend(s) available.",
    )
    return checks


_RECOMMENDATIONS = {
    "python_version": "Install Python 3.11 or newer and rerun `relaypass doctor`.",
    "git_binary": "Install Git on PATH, or use `--allow-non-git` for non-git workflows.",
    "git_workspace": "Use a Git work tree with an initial commit before `--worktree`, or use `--allow-non-git`.",
    "state_dir_writable": "Choose a writable directory with `--state-dir PATH`.",
    "state_lock": "Wait for active relaypass operations to finish, then rerun `relaypass doctor`.",
    "active_slots": "Inspect active.json and use `relaypass jobs` and `relaypass cancel JOB_ID` for confirmed stale jobs.",
    "stale_running_jobs": "Run `relaypass doctor --fix` to reconcile stale running job records whose runner processes exited.",
    "remote_mcp_policy": "Harden remote MCP flags (--allowed-root, --disable-verify-cmds, Bearer auth on loopback).",
    "state_disk_usage": "Review cleanup with `relaypass prune --dry-run` before pruning old jobs.",
    "backends": "Install and authenticate a supported backend CLI, then verify it with `relaypass probe`.",
}


def run_doctor(
    store: JobStore,
    *,
    cwd: Path | None = None,
    backends: list[str] | None = None,
    binaries: dict[str, str] | None = None,
    stale_job_threshold: int = 20,
    large_state_mb: float = 50.0,
    use_cache: bool = True,
    fix: bool = False,
    fix_dry_run: bool = False,
    mcp_policy: McpPolicy | None = None,
    mcp_transport: str = "http",
    mcp_host: str = "127.0.0.1",
    mcp_allow_no_auth: bool = False,
) -> dict[str, Any]:
    package_dir = Path(__file__).resolve().parent
    runtime = {
        "relaypass_version": __version__,
        "python_version": platform.python_version(),
        "platform": platform.system(),
        "sys_platform": sys.platform,
        "py_typed": (package_dir / "py.typed").is_file(),
        "module_entrypoint": (package_dir / "__main__.py").is_file(),
    }
    git = _inspect_git(cwd)
    remediation = remediate_state(store, dry_run=bool(fix_dry_run)) if fix or fix_dry_run else None
    state = _inspect_state(store)
    backend_summary = _inspect_backends(
        backends,
        binaries,
        cache_path=store.root / "probe_cache.json" if use_cache else None,
        use_cache=use_cache,
    )
    checks = _build_checks(runtime, git, state, backend_summary, stale_job_threshold, large_state_mb)
    mcp_audit = (
        audit_mcp_policy(
            mcp_policy,
            transport=mcp_transport,
            host=mcp_host,
            allow_no_auth=mcp_allow_no_auth,
        )
        if mcp_policy is not None
        else None
    )
    if mcp_audit is not None:
        checks.append({
            "name": "remote_mcp_policy",
            "status": mcp_audit["status"],
            "detail": f"Remote MCP policy audit status: {mcp_audit['status']}.",
        })
    statuses = {check["status"] for check in checks}
    status = "fail" if "fail" in statuses else "warn" if "warn" in statuses else "ok"
    recommendations = [_RECOMMENDATIONS[check["name"]] for check in checks if check["status"] != "pass"]
    report = {
        "checked_at": utc_now(),
        "status": status,
        "runtime": runtime,
        "git": git,
        "state": state,
        "backends": backend_summary,
        "checks": checks,
        "recommendations": recommendations,
    }
    if mcp_audit is not None:
        report["mcp_policy_audit"] = mcp_audit
    if remediation is not None:
        report["remediation"] = remediation
    return report
