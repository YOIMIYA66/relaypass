"""MCP tool declarations and fail-closed dispatch onto the public relaypass API."""

from __future__ import annotations

import copy
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .apply import apply_job_patch, check_patch_overlaps
from .core import DEFAULT_TIMEOUT_SECONDS, RelayError
from .doctor import run_doctor
from .flow_spec import load_flow_spec, run_flow_spec
from .mcp_async import AsyncJobManager
from .mcp_hub_tools import build_hub_tool_specs
from .mcp_policy import FlowCache, _flow_cache_key
from .mcp_profiles import tool_annotations_for
from .mcp_remote_tools import build_remote_tool_specs
from .probe_cache import probe_backends_cached
from .prune import prune_jobs
from .report import generate_job_report
from .runner import (
    accept_job,
    cancel_job,
    list_jobs_summary,
    probe_backends,
    reply_job,
    revert_job,
    review_job,
    run_cycle,
    show_status,
    start_job,
)
from .store import JobStore

# (JSON Schema type, description, optional constraints such as enum/default/minimum)
Property = tuple[Any, ...]
Handler = Callable[..., dict[str, Any]]

_HANDLERS: dict[str, Handler] = {}
_SPECS: dict[str, tuple[dict[str, Property], tuple[str, ...]]] = {}
_STREAMING_TOOLS = frozenset({
    "relaypass_start", "relaypass_reply", "relaypass_review", "relaypass_cycle", "relaypass_flow_run",
})
_ASYNC_TOOLS = frozenset({"relaypass_dispatch", "relaypass_poll", "relaypass_wait"})
_ALLOWED_ROOTS_TOOLS = frozenset({"relaypass_submit_decision", "relaypass_request_decision"})


def _event_kwargs(on_event: Callable[[dict[str, Any]], None] | None) -> dict[str, Any]:
    return {"on_event": on_event} if on_event is not None else {}


def _split(prop: Property) -> tuple[str, str, dict[str, Any]]:
    kind, text, *extra = prop
    return kind, text, extra[0] if extra else {}


def _path(value: str) -> Path:
    return Path(value).expanduser()


def _probe(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    if not args["use_cache"]:
        return probe_backends(args["backends"])
    return probe_backends_cached(args["backends"], cache_path=store.root / "probe_cache.json")


def _doctor(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return run_doctor(
        store,
        cwd=_path(args["cwd"]) if args["cwd"] else None,
        backends=args["backends"],
        use_cache=args["use_cache"],
    )


def _start(
    store: JobStore, args: dict[str, Any], *, on_event: Callable[[dict[str, Any]], None] | None = None
) -> dict[str, Any]:
    return start_job(
        store,
        cwd=_path(args["cwd"]),
        brief=args["brief"],
        backend=args["backend"],
        role=args["role"],
        model=args["model"],
        effort=args["effort"],
        job_id=args["job_id"],
        allow_globs=args["allow"],
        deny_globs=args["deny"],
        verify_cmds=args["verify_cmds"],
        forbid_commit=not args["allow_commit"],
        allow_non_git=args["allow_non_git"],
        enforce_verify=args["enforce_verify"],
        use_worktree=args["worktree"],
        worktree_mode=args["worktree_mode"],
        protect_default_branch=args["protect_default_branch"],
        max_files_changed=args["max_files_changed"],
        max_diff_lines=args["max_diff_lines"],
        block_secrets=args["block_secrets"],
        quiet=True,
        timeout=args["timeout"],
        **_event_kwargs(on_event),
    )


def _reply(
    store: JobStore, args: dict[str, Any], *, on_event: Callable[[dict[str, Any]], None] | None = None
) -> dict[str, Any]:
    return reply_job(
        store,
        job_id=args["job_id"],
        message=args["message"],
        quiet=True,
        timeout=args["timeout"],
        **_event_kwargs(on_event),
    )


def _review(
    store: JobStore, args: dict[str, Any], *, on_event: Callable[[dict[str, Any]], None] | None = None
) -> dict[str, Any]:
    return review_job(
        store,
        job_id=args["job_id"],
        reviewer_backend=args["backend"],
        reviewer_model=args["model"],
        reviewer_effort=args["effort"],
        verify_cmds=args["verify_cmds"],
        resume_reviewer=args["resume_reviewer"],
        quiet=True,
        timeout=args["timeout"],
        **_event_kwargs(on_event),
    )


def _cycle(
    store: JobStore, args: dict[str, Any], *, on_event: Callable[[dict[str, Any]], None] | None = None
) -> dict[str, Any]:
    return run_cycle(
        store,
        cwd=_path(args["cwd"]),
        brief=args["brief"],
        backend=args["backend"],
        model=args["model"],
        effort=args["effort"],
        reviewer_backend=args["reviewer_backend"],
        reviewer_model=args["reviewer_model"],
        reviewer_effort=args["reviewer_effort"],
        job_id=args["job_id"],
        review=args["review"],
        allow_globs=args["allow"],
        deny_globs=args["deny"],
        verify_cmds=args["verify_cmds"],
        enforce_verify=True if args["enforce_verify"] else None,
        use_worktree=args["worktree"],
        worktree_mode=args["worktree_mode"],
        protect_default_branch=args["protect_default_branch"],
        max_files_changed=args["max_files_changed"],
        max_diff_lines=args["max_diff_lines"],
        block_secrets=args["block_secrets"],
        resume_reviewer=args["resume_reviewer"],
        quiet=True,
        max_fix_rounds=args["max_fix_rounds"],
        max_credits=args["max_credits"],
        max_cost_usd=args["max_cost_usd"],
        timeout=args["timeout"],
        **_event_kwargs(on_event),
    )


def _apply(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    job_ids = args["job_ids"] or []
    if args["check_overlaps"]:
        if not job_ids:
            raise RelayError("invalid_args", "relaypass_apply: job_ids is required when check_overlaps is true")
        return check_patch_overlaps(store, job_ids)
    job_id = args["job_id"]
    if job_id is None and len(job_ids) == 1:
        job_id = job_ids[0]
    if job_id is None:
        raise RelayError("invalid_args", "relaypass_apply: job_id (or exactly one job_ids) is required")
    target = args["target_cwd"]
    return apply_job_patch(
        store,
        job_id=job_id,
        target_cwd=_path(target) if target else None,
        check_only=args["check"],
        three_way=args["three_way"],
        accept_after=args["accept"],
    )


def _accept(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return accept_job(
        store, job_id=args["job_id"], note=args["note"] or "", keep_worktree=args["keep_worktree"]
    )


def _revert(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return revert_job(store, job_id=args["job_id"], reason=args["reason"] or "")


def _cancel(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return cancel_job(
        store, job_id=args["job_id"], reason=args["reason"] or "", keep_worktree=args["keep_worktree"]
    )


def _prune(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return prune_jobs(
        store,
        keep_last=args["keep_last"],
        older_than_days=args["older_than_days"],
        dry_run=args["dry_run"],
    )


def _report(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return generate_job_report(
        store,
        args["job_id"],
        fmt=args["format"],
        output_path=None,
        include_patch=args["include_patch"],
        max_patch_bytes=args["max_patch_bytes"],
    )


def _flow_run(
    store: JobStore,
    args: dict[str, Any],
    *,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    flow_cache: FlowCache | None = None,
) -> dict[str, Any]:
    cwd = _path(args["cwd"])
    spec_path = _path(args["spec_path"])
    key = _flow_cache_key(str(cwd), str(spec_path))
    spec = flow_cache.get(key) if flow_cache is not None else None
    if spec is None:
        spec = load_flow_spec(spec_path, config_cwd=cwd)
        if flow_cache is not None:
            flow_cache[key] = spec
    return run_flow_spec(
        spec,
        cwd=cwd,
        store=store,
        flow_id=args["flow_id"],
        resume_from=args["resume_from"],
        dry_run=args["dry_run"],
        max_workers=args["max_workers"],
        **_event_kwargs(on_event),
    )


def _define(
    name: str,
    description: str,
    properties: dict[str, Property],
    required: tuple[str, ...],
    handler: Handler,
) -> dict[str, Any]:
    schema_props: dict[str, dict[str, Any]] = {}
    for key, prop in properties.items():
        kind, text, extra = _split(prop)
        schema_props[key] = {"type": kind, "description": text, **extra}
    _SPECS[name] = (properties, required)
    _HANDLERS[name] = handler
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": schema_props, "required": list(required)},
        "annotations": tool_annotations_for(name),
    }


MCP_TOOLS: tuple[dict[str, Any], ...] = (
    _define(
        "relaypass_probe",
        "Inspect which official relaypass CLI backends are installed and report availability, versions, and models.",
        {
            "backends": ("array", "Optional subset of backend names to probe; defaults to every official backend.", {"items": {"type": "string"}}),
            "use_cache": ("boolean", "Reuse the binary-fingerprint probe cache when true.", {"default": True}),
        },
        (),
        _probe,
    ),
    _define(
        "relaypass_doctor",
        "Run one-shot runtime, Git, state-directory, and backend diagnostics.",
        {
            "cwd": ("string", "Directory to inspect; defaults to the server process working directory."),
            "backends": ("array", "Optional subset of backend names to probe.", {"items": {"type": "string"}}),
            "use_cache": ("boolean", "Reuse the binary-fingerprint probe cache when true.", {"default": True}),
        },
        (),
        _doctor,
    ),
    _define(
        "relaypass_start",
        "Start one gated relaypass job (a single backend turn protected by mechanical safety gates).",
        {
            "cwd": ("string", "Working directory the job operates in."),
            "brief": ("string", "Task brief handed to the backend."),
            "backend": ("string", "Backend name, for example the name of an installed official CLI."),
            "role": ("string", "Job role; readonly jobs cannot modify files.", {"enum": ["worker", "readonly"], "default": "worker"}),
            "model": ("string", "Optional model override for the backend."),
            "effort": ("string", "Optional reasoning-effort override."),
            "job_id": ("string", "Optional explicit job identifier override."),
            "allow": ("array", "Globs restricting which files the job may modify.", {"items": {"type": "string"}}),
            "deny": ("array", "Globs the job must never read or modify.", {"items": {"type": "string"}}),
            "verify_cmds": ("array", "Commands that must pass before the job can be accepted.", {"items": {"type": "string"}}),
            "enforce_verify": ("boolean", "Fail the gate when a verification command fails.", {"default": False}),
            "worktree": ("boolean", "Run the job in an isolated git worktree.", {"default": False}),
            "worktree_mode": ("string", "Worktree policy: never, auto, or always.", {"enum": ["never", "auto", "always"]}),
            "protect_default_branch": ("boolean", "Fail closed when editing directly on the default branch.", {"default": False}),
            "max_files_changed": ("integer", "Maximum files the job may modify.", {"minimum": 1}),
            "max_diff_lines": ("integer", "Maximum added/deleted diff lines allowed.", {"minimum": 1}),
            "block_secrets": ("boolean", "Fail the gate when added lines match known secret patterns.", {"default": False}),
            "allow_commit": ("boolean", "Permit the backend to create git commits.", {"default": False}),
            "allow_non_git": ("boolean", "Permit running in a directory that is not a git work tree.", {"default": False}),
            "timeout": ("integer", "Backend turn timeout in seconds.", {"default": DEFAULT_TIMEOUT_SECONDS, "minimum": 1}),
        },
        ("cwd", "brief", "backend"),
        _start,
    ),
    _define(
        "relaypass_reply",
        "Resume an existing job in its native backend session with a coordinator message.",
        {
            "job_id": ("string", "Identifier of the job to resume."),
            "message": ("string", "Coordinator reply handed to the backend session."),
            "timeout": ("integer", "Backend turn timeout in seconds.", {"default": DEFAULT_TIMEOUT_SECONDS, "minimum": 1}),
        },
        ("job_id", "message"),
        _reply,
    ),
    _define(
        "relaypass_review",
        "Run an independent zero-context read-only review of an existing job.",
        {
            "job_id": ("string", "Identifier of the job to review."),
            "backend": ("string", "Reviewer backend name."),
            "model": ("string", "Optional reviewer model override."),
            "effort": ("string", "Optional reviewer reasoning-effort override."),
            "verify_cmds": ("array", "Verification commands the reviewer must check.", {"items": {"type": "string"}}),
            "resume_reviewer": ("boolean", "Warm-resume the prior reviewer session when supported by the adapter."),
            "timeout": ("integer", "Reviewer turn timeout in seconds.", {"default": DEFAULT_TIMEOUT_SECONDS, "minimum": 1}),
        },
        ("job_id", "backend"),
        _review,
    ),
    _define(
        "relaypass_cycle",
        "Run a full gated cycle: worker, verification, optional independent review, and bounded rework rounds.",
        {
            "cwd": ("string", "Working directory the cycle operates in."),
            "brief": ("string", "Task brief handed to the worker backend."),
            "backend": ("string", "Worker backend name."),
            "model": ("string", "Optional worker model override."),
            "effort": ("string", "Optional worker reasoning-effort override."),
            "reviewer_backend": ("string", "Optional reviewer backend name; defaults to the worker backend."),
            "reviewer_model": ("string", "Optional reviewer model override."),
            "reviewer_effort": ("string", "Optional reviewer reasoning-effort override."),
            "job_id": ("string", "Optional explicit job identifier override."),
            "review": ("boolean", "Run the independent review step.", {"default": True}),
            "allow": ("array", "Globs restricting which files the worker may modify.", {"items": {"type": "string"}}),
            "deny": ("array", "Globs the worker must never read or modify.", {"items": {"type": "string"}}),
            "verify_cmds": ("array", "Commands that must pass before the cycle can be accepted.", {"items": {"type": "string"}}),
            "enforce_verify": ("boolean", "Fail the gate when a verification command fails.", {"default": False}),
            "worktree": ("boolean", "Run the worker in an isolated git worktree.", {"default": False}),
            "worktree_mode": ("string", "Worktree policy: never, auto, or always.", {"enum": ["never", "auto", "always"]}),
            "protect_default_branch": ("boolean", "Fail closed when editing directly on the default branch.", {"default": False}),
            "max_files_changed": ("integer", "Maximum files the worker may modify.", {"minimum": 1}),
            "max_diff_lines": ("integer", "Maximum added/deleted diff lines allowed.", {"minimum": 1}),
            "block_secrets": ("boolean", "Fail the gate when added lines match known secret patterns.", {"default": False}),
            "resume_reviewer": ("boolean", "Warm-resume the prior reviewer session on re-review when supported."),
            "max_fix_rounds": ("integer", "Maximum number of bounded rework rounds.", {"default": 1, "minimum": 0}),
            "max_credits": ("number", "Optional credit budget guard.", {"minimum": 0}),
            "max_cost_usd": ("number", "Optional spend guard in USD.", {"minimum": 0}),
            "timeout": ("integer", "Per-turn timeout in seconds.", {"default": DEFAULT_TIMEOUT_SECONDS, "minimum": 1}),
        },
        ("cwd", "brief", "backend"),
        _cycle,
    ),
    _define(
        "relaypass_status",
        "Inspect one persisted job, including its recorded rounds.",
        {"job_id": ("string", "Identifier of the job to inspect.")},
        ("job_id",),
        lambda store, args: show_status(store, job_id=args["job_id"]),
    ),
    _define(
        "relaypass_report",
        "Generate an inline Markdown or HTML audit report for a persisted job.",
        {
            "job_id": ("string", "Identifier of the job to report."),
            "format": ("string", "Report output format.", {"enum": ["markdown", "html"], "default": "markdown"}),
            "include_patch": ("boolean", "Include the job patch in the report.", {"default": True}),
            "max_patch_bytes": ("integer", "Maximum patch bytes to include.", {"default": 200000, "minimum": 1}),
        },
        ("job_id",),
        _report,
    ),
    _define(
        "relaypass_flow_run",
        "Validate and execute a declarative TOML workflow DAG with persisted checkpoints.",
        {
            "spec_path": ("string", "Path to a declarative .toml flow specification."),
            "cwd": ("string", "Working directory the flow operates in."),
            "flow_id": ("string", "Optional checkpoint flow ID override."),
            "resume_from": ("string", "Optional prior checkpoint flow ID to resume from."),
            "dry_run": ("boolean", "Validate the DAG and return execution layers and Mermaid without backend calls.", {"default": False}),
            "max_workers": ("integer", "Maximum parallel workers for multi-step layers.", {"default": 4, "minimum": 1}),
        },
        ("spec_path", "cwd"),
        _flow_run,
    ),
    _define(
        "relaypass_jobs",
        "List active slots and the most recently updated jobs.",
        {"limit": ("integer", "Maximum number of jobs to return.", {"default": 20, "minimum": 1})},
        (),
        lambda store, args: list_jobs_summary(store, limit=args["limit"]),
    ),
    _define(
        "relaypass_apply",
        "Safely check or apply a job patch: overlap check, dry-run check, three-way apply, optional accept.",
        {
            "job_id": ("string", "Identifier of the single job whose patch is checked or applied."),
            "job_ids": ("array", "Job identifiers; required for overlap checks.", {"items": {"type": "string"}}),
            "check_overlaps": ("boolean", "Only report files touched by two or more of job_ids.", {"default": False}),
            "check": ("boolean", "Run git apply --check without modifying the target.", {"default": False}),
            "three_way": ("boolean", "Attempt a three-way merge when applying.", {"default": True}),
            "target_cwd": ("string", "Apply target directory; defaults to the job source directory."),
            "accept": ("boolean", "Accept the job after a successful apply.", {"default": False}),
        },
        (),
        _apply,
    ),
    _define(
        "relaypass_accept",
        "Accept a finished job and optionally remove its isolated worktree.",
        {
            "job_id": ("string", "Identifier of the job to accept."),
            "note": ("string", "Optional acceptance note."),
            "keep_worktree": ("boolean", "Keep the job worktree instead of removing it.", {"default": False}),
        },
        ("job_id",),
        _accept,
    ),
    _define(
        "relaypass_revert",
        "Safely revert every file a job touched.",
        {
            "job_id": ("string", "Identifier of the job to revert."),
            "reason": ("string", "Optional reason recorded with the revert."),
        },
        ("job_id",),
        _revert,
    ),
    _define(
        "relaypass_cancel",
        "Cancel a job and optionally keep its isolated worktree.",
        {
            "job_id": ("string", "Identifier of the job to cancel."),
            "reason": ("string", "Optional reason recorded with the cancellation."),
            "keep_worktree": ("boolean", "Keep the job worktree instead of removing it.", {"default": False}),
        },
        ("job_id",),
        _cancel,
    ),
    _define(
        "relaypass_prune",
        "Clean up old terminal job directories that are provably idle.",
        {
            "keep_last": ("integer", "Keep the newest N prunable jobs.", {"minimum": 0}),
            "older_than_days": ("integer", "Prune jobs older than this many days.", {"minimum": 0}),
            "dry_run": ("boolean", "Report what would be pruned without deleting anything.", {"default": False}),
        },
        (),
        _prune,
    ),
)


def list_tool_definitions() -> list[dict[str, Any]]:
    """Return fresh tool definitions so callers cannot mutate the shared registry."""
    return copy.deepcopy(list(MCP_TOOLS))


def _check_value(tool: str, key: str, value: Any, kind: str, extra: dict[str, Any]) -> None:
    valid = {
        "string": lambda v: isinstance(v, str),
        "boolean": lambda v: isinstance(v, bool),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v),
        "array": lambda v: isinstance(v, list) and all(isinstance(item, str) for item in v),
        "object": lambda v: isinstance(v, dict),
    }[kind](value)
    if "enum" in extra:
        valid = valid and value in extra["enum"]
    if "minimum" in extra:
        valid = valid and value >= extra["minimum"]
    if "maximum" in extra:
        valid = valid and value <= extra["maximum"]
    if not valid:
        if tool.startswith("relaypass_artifact_"):
            raise RelayError("invalid_args", f"{tool}: invalid {key}")
        raise RelayError("invalid_args", f"{tool}: argument {key!r} must be {kind}{_expectation(kind, extra)} (got {value!r})")


def _expectation(kind: str, extra: dict[str, Any]) -> str:
    if "enum" in extra:
        return f" one of {extra['enum']}"
    if "minimum" in extra and "maximum" in extra:
        return f" between {extra['minimum']} and {extra['maximum']}"
    if "minimum" in extra:
        return f" >= {extra['minimum']}"
    if "maximum" in extra:
        return f" <= {extra['maximum']}"
    return " of strings" if kind == "array" else ""


def validate_arguments(name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Validate tool arguments against the declared schema and return a complete argument dict."""
    properties, required = _SPECS[name]
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise RelayError("invalid_args", f"{name}: arguments must be a JSON object (got {type(arguments).__name__})")
    out: dict[str, Any] = {}
    for key, value in arguments.items():
        if key not in properties:
            if name.startswith("relaypass_artifact_"):
                raise RelayError("invalid_args", "Unknown artifact argument")
            raise RelayError("invalid_args", f"{name}: unknown argument {key!r}; expected one of {sorted(properties)}")
        kind, _text, extra = _split(properties[key])
        if value is None:
            continue
        _check_value(name, key, value, kind, extra)
        out[key] = value
    for key, prop in properties.items():
        out.setdefault(key, _split(prop)[2].get("default"))
    missing = [key for key in required if out.get(key) is None]
    if missing:
        raise RelayError("invalid_args", f"{name}: missing required argument(s) {missing}")
    return out


def dispatch_tool_call(
    store: JobStore,
    name: str,
    arguments: dict[str, Any] | None,
    *,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    async_manager: AsyncJobManager | None = None,
    flow_cache: FlowCache | None = None,
    allowed_roots: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """Execute one MCP tool call and return its JSON-serializable payload.

    Runner calls always pass quiet=True so nothing is written to stdout, which would corrupt MCP framing.
    """
    handler = _HANDLERS.get(name)
    if handler is None:
        raise RelayError("unknown_tool", f"Unknown tool {name!r}; call tools/list for the available tools")
    validated = validate_arguments(name, arguments)
    if name == "relaypass_dispatch":
        return handler(store, validated, async_manager=async_manager, flow_cache=flow_cache)
    if name in _ASYNC_TOOLS:
        return handler(store, validated, async_manager=async_manager)
    if name == "relaypass_flow_run":
        return handler(store, validated, on_event=on_event, flow_cache=flow_cache)
    if on_event is not None and name in _STREAMING_TOOLS:
        return handler(store, validated, on_event=on_event)
    if name in _ALLOWED_ROOTS_TOOLS:
        return handler(store, validated, allowed_roots=allowed_roots)
    return handler(store, validated)


MCP_TOOLS = (
    MCP_TOOLS
    + tuple(_define(*spec) for spec in build_remote_tool_specs(dispatch_tool_call, validate_arguments))
    + tuple(_define(*spec) for spec in build_hub_tool_specs())
)
