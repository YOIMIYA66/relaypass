"""Fail-closed server-side caller policy for MCP tool calls and resource reads.

This module is intentionally transport-agnostic and dependency-free: it inspects the
same JSON arguments that `relaypass.mcp_tools` validates, so a caller cannot bypass a
policy by reaching a different transport (stdio or HTTP).
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .core import RelayError
from .mcp_profiles import DEFAULT_TOOL_PROFILE, allowed_tools_for_profile, normalize_tool_profile
from .store import JOB_ID_RE, JobStore

_READ_ONLY_TOOLS = frozenset({
    "relaypass_probe",
    "relaypass_doctor",
    "relaypass_status",
    "relaypass_jobs",
    "relaypass_report",
    "relaypass_stats",
    "relaypass_validate",
    "relaypass_poll",
    "relaypass_wait",
    "relaypass_repo_status",
    "relaypass_repo_diff",
    "relaypass_repo_read",
    "relaypass_artifact_list",
    "relaypass_artifact_get",
    "relaypass_thread_list",
    "relaypass_thread_get",
    "relaypass_inbox",
    "relaypass_approvals",
    "relaypass_decisions",
})

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_SHELL_META_RE = re.compile(r"[;&|`$(){}<>\n\r]")
_JOB_URI_PREFIX = "relaypass://job/"
_REPORT_SUFFIX = "/report"
_MAX_DISPATCH_DEPTH = 8


@dataclass(frozen=True)
class McpPolicy:
    """Immutable caller policy. Empty collections mean "unrestricted"; unknown tools fail closed."""

    allowed_roots: tuple[Path, ...] = ()
    allowed_backends: frozenset[str] = frozenset()
    require_worktree: bool = False
    read_only: bool = False
    disable_verify_cmds: bool = False
    verify_cmd_allowlist: tuple[str, ...] = ()
    require_approval: bool = False
    tool_profile: str = DEFAULT_TOOL_PROFILE

    def to_summary(self) -> dict[str, Any]:
        return {
            "allowed_roots": [str(root) for root in self.allowed_roots],
            "allowed_backends": sorted(self.allowed_backends),
            "require_worktree": self.require_worktree,
            "read_only": self.read_only,
            "disable_verify_cmds": self.disable_verify_cmds,
            "verify_cmd_allowlist": list(self.verify_cmd_allowlist),
            "require_approval": self.require_approval,
            "tool_profile": self.tool_profile,
        }


def _iter_values(value: Iterable[Any] | str | Path | None) -> tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, Path)):
        return (value,)
    return tuple(value)


def build_mcp_policy(
    allowed_roots: Iterable[str | Path] | str | Path | None = None,
    allowed_backends: Iterable[str] | str | None = None,
    require_worktree: bool = False,
    read_only: bool = False,
    disable_verify_cmds: bool = False,
    verify_cmd_allowlist: Iterable[str] | str | None = None,
    require_approval: bool = False,
    tool_profile: str | None = None,
) -> McpPolicy:
    """Validate inputs and normalize a policy; non-existent/file roots are rejected."""
    normalized_profile = normalize_tool_profile(tool_profile)
    roots: list[Path] = []
    seen: set[str] = set()
    for raw in _iter_values(allowed_roots):
        resolved = Path(raw).expanduser().resolve()
        if not resolved.is_dir():
            raise RelayError("invalid_args", f"allowed root {str(raw)!r} must be an existing directory")
        if _case_key(resolved) not in seen:
            seen.add(_case_key(resolved))
            roots.append(resolved)
    backends = frozenset(
        name.strip().lower() for name in _iter_values(allowed_backends) if isinstance(name, str) and name.strip()
    )
    allowlist = tuple(
        command.strip() for command in _iter_values(verify_cmd_allowlist) if isinstance(command, str) and command.strip()
    )
    return McpPolicy(
        allowed_roots=tuple(roots),
        allowed_backends=backends,
        require_worktree=require_worktree,
        read_only=read_only,
        disable_verify_cmds=disable_verify_cmds,
        verify_cmd_allowlist=allowlist,
        require_approval=require_approval,
        tool_profile=normalized_profile,
    )


def _case_key(path: Path) -> str:
    text = os.path.normcase(str(path))
    return text.casefold() if sys.platform == "darwin" else text


def _within_roots(candidate: Path, roots: tuple[Path, ...]) -> bool:
    candidate_key = _case_key(candidate)
    for root in roots:
        root_key = _case_key(root)
        prefix = root_key if root_key.endswith(os.sep) else root_key + os.sep
        if candidate_key == root_key or candidate_key.startswith(prefix):
            return True
    return False


def _is_link_or_junction(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(is_junction is not None and is_junction())


def _root_entries(path: Path) -> list[Path]:
    """Read a regular UTF-8 file. Allow stale entries for tunnel remove-root."""
    try:
        path = path.expanduser().absolute()
        for part in (path, *path.parents):
            if _is_link_or_junction(part) or getattr(part.lstat(), "st_file_attributes", 0) & 0x400:
                raise RelayError("invalid_args", "linked allowed roots file or ancestor")
        if not path.is_file():
            raise RelayError("invalid_args", "expected a regular allowed roots file")
        with path.open(encoding="utf-8-sig") as source:
            if not os.path.samestat(path.lstat(), os.fstat(source.fileno())):
                raise RelayError("invalid_args", "allowed roots file changed while opening")
            return [Path(s) for line in source if (s := line.strip()) and not s.startswith("#")]
    except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
        raise RelayError("invalid_args", "cannot read allowed roots file") from exc


def load_allowed_roots_file(path: Path) -> list[Path]:
    """Apply the same expansion and validation as repeated --allowed-root."""
    entries = _root_entries(path)
    if not entries:
        raise RelayError("invalid_args", "allowed roots file has no entries")
    try:
        return list(build_mcp_policy(entries).allowed_roots)
    except (OSError, ValueError, RuntimeError) as exc:
        raise RelayError("invalid_args", "invalid allowed roots entry") from exc


def _reject_escaping_ancestors(raw: Path, roots: tuple[Path, ...], label: str, original: str | Path) -> None:
    probe = raw
    while True:
        if _is_link_or_junction(probe) and not _within_roots(probe.resolve(), roots):
            raise RelayError(
                "policy_denied",
                f"{label} {str(original)!r} escapes the allowed roots via symlink {str(probe)!r}",
            )
        parent = probe.parent
        if parent == probe:
            return
        probe = parent


def canonicalize_under_roots(
    path: str | Path,
    allowed_roots: tuple[Path, ...],
    *,
    label: str = "path",
    allow_missing_leaf: bool = False,
) -> Path:
    """Resolve `path`, rejecting traversal and symlink/junction escapes outside `allowed_roots`."""
    raw = Path(path).expanduser()
    if not raw.is_absolute():
        raw = Path.cwd() / raw
    resolved = raw.resolve()
    if not allowed_roots:
        return resolved
    if not allow_missing_leaf and not resolved.exists():
        raise RelayError("policy_denied", f"{label} {str(path)!r} does not exist")
    _reject_escaping_ancestors(raw, allowed_roots, label, path)
    if not _within_roots(resolved, allowed_roots):
        raise RelayError("policy_denied", f"{label} {str(path)!r} is outside the allowed roots")
    return resolved


def is_mutating_tool(name: str, arguments: dict[str, Any] | None, *, _depth: int = 0) -> bool:
    """Classify a tool call; unknown tools and malformed dispatch targets are mutating (fail closed)."""
    if _depth > _MAX_DISPATCH_DEPTH:
        return True
    args = arguments if isinstance(arguments, dict) else {}
    if name in _READ_ONLY_TOOLS:
        return False
    if name == "relaypass_start":
        return args.get("role") != "readonly"
    if name == "relaypass_review":
        return False
    if name == "relaypass_apply":
        return not (args.get("check_overlaps") is True or args.get("check") is True)
    if name == "relaypass_flow_run":
        return args.get("dry_run") is not True
    if name == "relaypass_prune":
        return args.get("dry_run") is not True
    if name == "relaypass_dispatch":
        target = args.get("tool")
        if not isinstance(target, str) or not target.strip():
            return True
        inner = args.get("arguments")
        return is_mutating_tool(target, inner if isinstance(inner, dict) else {}, _depth=_depth + 1)
    return True


def _load_job(store: JobStore, job_id: Any) -> dict[str, Any] | None:
    if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
        return None
    try:
        return store.load_job(job_id)
    except (RelayError, OSError, ValueError):
        return None


def _referenced_job_ids(store: JobStore, args: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for key in ("job_id", "task_id"):
        value = args.get(key)
        if isinstance(value, str) and value:
            ids.append(value)
    job_ids = args.get("job_ids")
    if isinstance(job_ids, list):
        ids.extend(item for item in job_ids if isinstance(item, str) and item)
    task_id = args.get("task_id")
    if isinstance(task_id, str) and JOB_ID_RE.fullmatch(task_id):
        task_file = store.root / "async_tasks" / f"{task_id}.json"
        if task_file.is_file():
            try:
                import json

                rec = json.loads(task_file.read_text(encoding="utf-8"))
                linked = rec.get("job_id") if isinstance(rec, dict) else None
                if isinstance(linked, str) and linked and linked not in ids:
                    ids.append(linked)
            except (OSError, ValueError):
                pass
    return ids


def _check_roots(policy: McpPolicy, store: JobStore, args: dict[str, Any]) -> None:
    roots = policy.allowed_roots
    if not roots:
        return
    base_cwd: Path | None = None
    for key in ("cwd", "target_cwd", "spec_path"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            resolved = canonicalize_under_roots(value, roots, label=key)
            if key == "cwd":
                base_cwd = resolved
    path_val = args.get("path")
    if isinstance(path_val, str) and path_val.strip():
        candidate = Path(path_val).expanduser()
        if not candidate.is_absolute() and base_cwd is not None:
            candidate = base_cwd / candidate
        canonicalize_under_roots(candidate, roots, label="path")
    for job_id in _referenced_job_ids(store, args):
        job = _load_job(store, job_id)
        if job is None:
            continue
        for field in ("source_cwd", "cwd"):
            value = job.get(field)
            if isinstance(value, str) and value.strip():
                canonicalize_under_roots(
                    value, roots, label=f"job {job_id} {field}", allow_missing_leaf=True
                )


def _verify_backend(tool: str, value: Any, allowed: frozenset[str]) -> None:
    if not isinstance(value, str) or not value.strip():
        return
    if value.strip().lower() not in allowed:
        raise RelayError("policy_denied", f"{tool}: backend {value!r} is not allowed")


def _check_backends(policy: McpPolicy, store: JobStore, name: str, args: dict[str, Any]) -> None:
    allowed = policy.allowed_backends
    if not allowed:
        return
    for key in ("backend", "reviewer_backend"):
        _verify_backend(name, args.get(key), allowed)
    backends = args.get("backends")
    if isinstance(backends, list):
        for value in backends:
            _verify_backend(name, value, allowed)
    if name in ("relaypass_reply", "relaypass_review"):
        job = _load_job(store, args.get("job_id"))
        if job is not None:
            _verify_backend(name, job.get("backend"), allowed)


def _check_require_worktree(policy: McpPolicy, name: str, args: dict[str, Any]) -> None:
    if not policy.require_worktree:
        return
    role = args.get("role")
    is_worker_run = (name == "relaypass_start" and (role is None or role == "worker")) or name == "relaypass_cycle"
    if not is_worker_run:
        return
    if args.get("worktree") is True or args.get("worktree_mode") == "always":
        return
    raise RelayError(
        "policy_denied",
        f"{name} must run in an isolated worktree when require_worktree is enabled",
    )


def _command_allowed(command: str, allowlist: tuple[str, ...]) -> bool:
    stripped = command.strip()
    for allowed in allowlist:
        if stripped == allowed:
            return True
        if stripped.startswith(allowed + " ") and not _SHELL_META_RE.search(stripped):
            return True
    return False


def _check_verify(policy: McpPolicy, name: str, args: dict[str, Any]) -> None:
    raw = args.get("verify_cmds")
    if not isinstance(raw, list):
        return
    commands = [command for command in raw if isinstance(command, str) and command.strip()]
    if not commands:
        return
    if policy.disable_verify_cmds:
        raise RelayError("policy_denied", f"{name}: verify_cmds are disabled by policy")
    if not policy.verify_cmd_allowlist:
        return
    for command in commands:
        if not _command_allowed(command, policy.verify_cmd_allowlist):
            raise RelayError("policy_denied", f"{name}: verify command {command!r} is not in the allowlist")


def approval_required_action(
    policy: McpPolicy,
    name: str,
    arguments: dict[str, Any] | None,
    *,
    _depth: int = 0,
) -> tuple[str, str] | None:
    """Return `(action, summary)` when `policy.require_approval` pauses a high-risk mutation."""
    if not policy.require_approval or _depth > _MAX_DISPATCH_DEPTH:
        return None
    args = arguments if isinstance(arguments, dict) else {}
    if name == "relaypass_dispatch":
        target = args.get("tool")
        inner = args.get("arguments")
        if isinstance(target, str) and target.strip():
            return approval_required_action(
                policy, target, inner if isinstance(inner, dict) else {}, _depth=_depth + 1
            )
        return None
    if name == "relaypass_apply" and not (args.get("check_overlaps") is True or args.get("check") is True):
        return ("relaypass_apply", f"Apply patch from job {args.get('job_id') or args.get('job_ids')!r}")
    if name == "relaypass_revert":
        return ("relaypass_revert", f"Revert workspace changes from job {args.get('job_id')!r}")
    role = args.get("role")
    is_worker = (name == "relaypass_start" and (role is None or role == "worker")) or name == "relaypass_cycle"
    if is_worker and not (args.get("worktree") is True or args.get("worktree_mode") == "always"):
        return ("non_worktree_write", f"{name} requested non-worktree write in {args.get('cwd')!r}")
    raw_cmds = args.get("verify_cmds")
    if isinstance(raw_cmds, list):
        cmds = [cmd for cmd in raw_cmds if isinstance(cmd, str) and cmd.strip()]
        if cmds and not policy.verify_cmd_allowlist:
            return ("unapproved_verify_cmds", f"{name} requested {len(cmds)} unapproved verify command(s)")
    return None


def check_tool_policy(
    policy: McpPolicy,
    store: JobStore,
    name: str,
    arguments: dict[str, Any] | None,
    *,
    _depth: int = 0,
) -> None:
    """Raise `RelayError("policy_denied", ...)` when a tool call violates `policy`."""
    if _depth > _MAX_DISPATCH_DEPTH:
        raise RelayError("policy_denied", "relaypass_dispatch nesting exceeds the policy limit")
    allowed_tools = allowed_tools_for_profile(policy.tool_profile)
    if allowed_tools is not None and name not in allowed_tools:
        raise RelayError("policy_denied", f"{name} is not enabled in tool profile {policy.tool_profile!r}")
    args = arguments if isinstance(arguments, dict) else {}
    if policy.read_only and is_mutating_tool(name, args):
        raise RelayError("policy_denied", f"{name} is a mutating tool but the server is read-only")
    _check_roots(policy, store, args)
    _check_backends(policy, store, name, args)
    _check_require_worktree(policy, name, args)
    _check_verify(policy, name, args)
    if name == "relaypass_dispatch":
        target = args.get("tool")
        if not isinstance(target, str) or not target.strip():
            raise RelayError("policy_denied", "relaypass_dispatch requires a string 'tool' argument")
        inner_args = args.get("arguments")
        if inner_args is not None and not isinstance(inner_args, dict):
            raise RelayError("policy_denied", "relaypass_dispatch 'arguments' must be an object")
        check_tool_policy(policy, store, target, inner_args, _depth=_depth + 1)


def _job_id_from_uri(uri: str) -> str | None:
    if not uri.startswith(_JOB_URI_PREFIX):
        return None
    resource = uri[len(_JOB_URI_PREFIX):]
    if resource.endswith(_REPORT_SUFFIX):
        resource = resource[: -len(_REPORT_SUFFIX)]
    return resource if JOB_ID_RE.fullmatch(resource) else None


def check_resource_policy(policy: McpPolicy, store: JobStore, uri: str) -> None:
    """Enforce `allowed_roots` for `relaypass://job/<id>[/report]` resource reads."""
    roots = policy.allowed_roots
    if not roots or not isinstance(uri, str):
        return
    job_id = _job_id_from_uri(uri)
    if job_id is None:
        return
    job = _load_job(store, job_id)
    if job is None:
        return
    for field in ("source_cwd", "cwd"):
        value = job.get(field)
        if isinstance(value, str) and value.strip():
            canonicalize_under_roots(
                value, roots, label=f"resource {uri} {field}", allow_missing_leaf=True
            )


def _is_loopback(host: str) -> bool:
    return isinstance(host, str) and host.strip().lower() in _LOOPBACK_HOSTS


def audit_mcp_policy(
    policy: McpPolicy,
    *,
    transport: str = "http",
    host: str = "127.0.0.1",
    allow_no_auth: bool = False,
) -> dict[str, Any]:
    """Return structured `pass`/`warn`/`fail` diagnostics for `relaypass doctor` integration."""
    checks: list[dict[str, Any]] = []
    if transport == "http" and not policy.allowed_roots:
        checks.append({
            "name": "allowed_roots",
            "status": "warn",
            "detail": "HTTP transport has no allowed_roots; filesystem access is unrestricted",
        })
    else:
        detail = (
            f"{len(policy.allowed_roots)} allowed root(s)"
            if policy.allowed_roots
            else "unrestricted local (stdio) mode"
        )
        checks.append({"name": "allowed_roots", "status": "pass", "detail": detail})

    if not policy.disable_verify_cmds and not policy.verify_cmd_allowlist:
        checks.append({
            "name": "verify_cmds",
            "status": "warn",
            "detail": "verify_cmds are unrestricted; set disable_verify_cmds or verify_cmd_allowlist",
        })
    elif policy.disable_verify_cmds:
        checks.append({"name": "verify_cmds", "status": "pass", "detail": "verify_cmds are disabled"})
    else:
        checks.append({
            "name": "verify_cmds",
            "status": "pass",
            "detail": f"{len(policy.verify_cmd_allowlist)} allowlisted command(s)",
        })

    if allow_no_auth and not _is_loopback(host):
        checks.append({
            "name": "auth",
            "status": "fail",
            "detail": f"allow_no_auth is unsafe on non-loopback host {host!r}",
        })
    elif allow_no_auth:
        checks.append({
            "name": "auth",
            "status": "warn",
            "detail": "bearer authentication is disabled (allow_no_auth=True)",
        })
    else:
        checks.append({"name": "auth", "status": "pass", "detail": "bearer authentication is enforced"})

    statuses = {check["status"] for check in checks}
    overall = "fail" if "fail" in statuses else "warn" if "warn" in statuses else "pass"
    return {"status": overall, "checks": checks, "policy": policy.to_summary()}
