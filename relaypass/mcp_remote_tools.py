"""v1.8.0 MCP tools: async dispatch/poll/wait, bounded repo context, stats, and validate."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from .core import RelayError
from .mcp_async import (
    DEFAULT_MAX_DIFF_CHARS,
    DEFAULT_MAX_EVENTS,
    DEFAULT_WAIT_SECONDS,
    DISPATCHABLE_TOOLS,
    MAX_WAIT_SECONDS,
    AsyncJobManager,
)
from .mcp_policy import FlowCache
from .mcp_repo_tools import (
    DEFAULT_OUTPUT_BYTES,
    DEFAULT_STATUS_ENTRIES,
    MAX_OUTPUT_BYTES,
    MAX_STATUS_ENTRIES,
    repo_diff,
    repo_read,
    repo_status,
)
from .stats import collect_stats
from .store import JobStore
from .validate import TARGETS, validate_file

Property = tuple[Any, ...]
ToolSpec = tuple[str, str, dict[str, Property], tuple[str, ...], Callable[..., dict[str, Any]]]

_DEFAULT_ASYNC_MANAGER = AsyncJobManager()


def _path(value: str) -> Path:
    return Path(value).expanduser()


def _repo_status(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    del store
    return repo_status(_path(args["cwd"]), max_entries=args["max_entries"])


def _repo_diff(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    del store
    return repo_diff(
        _path(args["cwd"]),
        paths=args["paths"],
        staged=args["staged"],
        base_ref=args["base_ref"],
        head_ref=args["head_ref"],
        max_bytes=args["max_bytes"],
        redact=args["redact"],
    )


def _repo_read(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    del store
    return repo_read(
        _path(args["cwd"]),
        path=args["path"],
        start_line=args["start_line"],
        end_line=args["end_line"],
        max_bytes=args["max_bytes"],
        redact=args["redact"],
    )


def _stats(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return collect_stats(store, days=args["days"], backend=args["backend"])


def _validate(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    del store
    return validate_file(_path(args["path"]), target=args["target"], strict=args["strict"])


def _poll(
    store: JobStore,
    args: dict[str, Any],
    *,
    async_manager: AsyncJobManager | None = None,
) -> dict[str, Any]:
    manager = async_manager if async_manager is not None else _DEFAULT_ASYNC_MANAGER
    return manager.poll(
        store,
        task_id=args["task_id"],
        cursor=args["cursor"],
        max_events=args["max_events"],
        max_diff_chars=args["max_diff_chars"],
    )


def _wait(
    store: JobStore,
    args: dict[str, Any],
    *,
    async_manager: AsyncJobManager | None = None,
) -> dict[str, Any]:
    manager = async_manager if async_manager is not None else _DEFAULT_ASYNC_MANAGER
    return manager.wait(
        store,
        task_id=args["task_id"],
        cursor=args["cursor"],
        max_wait_seconds=args["max_wait_seconds"],
        max_events=args["max_events"],
        max_diff_chars=args["max_diff_chars"],
    )


def _context_tool_specs() -> tuple[ToolSpec, ...]:
    return (
        (
            "relaypass_repo_status",
            "Read bounded git branch, HEAD, and working-tree status for an authorized repository.",
            {
                "cwd": ("string", "Authorized git repository directory."),
                "max_entries": (
                    "integer",
                    "Maximum status entries to return.",
                    {"default": DEFAULT_STATUS_ENTRIES, "minimum": 1, "maximum": MAX_STATUS_ENTRIES},
                ),
            },
            ("cwd",),
            _repo_status,
        ),
        (
            "relaypass_repo_diff",
            "Read a root-confined, secret-redacted, byte-capped git diff (working tree, staged, or exact commit range).",
            {
                "cwd": ("string", "Authorized git repository directory."),
                "paths": ("array", "Optional repository-relative paths to scope the diff.", {"items": {"type": "string"}}),
                "staged": ("boolean", "Inspect staged (--cached) changes instead of working tree.", {"default": False}),
                "base_ref": ("string", "Optional git ref or commit range (e.g. 'HEAD~1', 'main', 'revA..revB', 'revA...revB'; cannot start with '-')."),
                "head_ref": ("string", "Optional second git ref to diff exactly from base_ref to head_ref (cannot be combined with staged=true or '..' range syntax)."),
                "max_bytes": (
                    "integer",
                    "Maximum UTF-8 bytes returned.",
                    {"default": DEFAULT_OUTPUT_BYTES, "minimum": 1, "maximum": MAX_OUTPUT_BYTES},
                ),
                "redact": ("boolean", "Redact known secret token patterns before returning.", {"default": True}),
            },
            ("cwd",),
            _repo_diff,
        ),
        (
            "relaypass_repo_read",
            "Read a root-confined, secret-redacted, byte-capped line slice of one text file.",
            {
                "cwd": ("string", "Authorized project directory."),
                "path": ("string", "Repository-relative path to read."),
                "start_line": ("integer", "1-indexed start line.", {"default": 1, "minimum": 1}),
                "end_line": ("integer", "Optional inclusive 1-indexed end line.", {"minimum": 1}),
                "max_bytes": (
                    "integer",
                    "Maximum UTF-8 bytes returned.",
                    {"default": DEFAULT_OUTPUT_BYTES, "minimum": 1, "maximum": MAX_OUTPUT_BYTES},
                ),
                "redact": ("boolean", "Redact known secret token patterns before returning.", {"default": True}),
            },
            ("cwd", "path"),
            _repo_read,
        ),
        (
            "relaypass_stats",
            "Summarize local job latency, gate pass/rework rates, and spend telemetry from the JobStore.",
            {
                "days": ("number", "Optional rolling lookback window in days.", {"minimum": 0}),
                "backend": ("string", "Optional backend name filter."),
            },
            (),
            _stats,
        ),
        (
            "relaypass_validate",
            "Validate a .relaypass.toml config, declarative flow.toml, or job.json against schema and semantic rules.",
            {
                "path": ("string", "Path to the config, flow, or job file to validate."),
                "target": ("string", "Validation target.", {"enum": list(TARGETS), "default": "auto"}),
                "strict": ("boolean", "Treat advisory warnings as validation errors.", {"default": False}),
            },
            ("path",),
            _validate,
        ),
    )


def build_remote_tool_specs(
    dispatch_sync: Callable[..., dict[str, Any]],
    validate_sync: Callable[[str, dict[str, Any] | None], dict[str, Any]],
) -> tuple[ToolSpec, ...]:
    """Return `(name, description, properties, required, handler)` tuples for v1.8.0 MCP tools."""

    def _dispatch(
        store: JobStore,
        args: dict[str, Any],
        *,
        async_manager: AsyncJobManager | None = None,
        flow_cache: FlowCache | None = None,
    ) -> dict[str, Any]:
        target_tool = args["tool"]
        if target_tool not in DISPATCHABLE_TOOLS:
            raise RelayError(
                "invalid_args",
                f"relaypass_dispatch: tool {target_tool!r} must be one of {sorted(DISPATCHABLE_TOOLS)}",
            )
        inner_args = args["arguments"] if args["arguments"] is not None else {}
        # Fail fast on schema/argument errors before launching a background worker thread.
        validate_sync(target_tool, inner_args)
        manager = async_manager if async_manager is not None else _DEFAULT_ASYNC_MANAGER

        def _execute(
            exec_args: dict[str, Any],
            on_event: Callable[[dict[str, Any]], None],
            *,
            flow_cache: FlowCache | None = None,
        ) -> dict[str, Any]:
            return dispatch_sync(store, target_tool, exec_args, on_event=on_event, flow_cache=flow_cache)

        return manager.dispatch(
            store,
            tool=target_tool,
            arguments=inner_args,
            execute=_execute,
            idempotency_key=args["idempotency_key"],
            flow_cache=flow_cache,
        )

    async_specs: tuple[ToolSpec, ...] = (
        (
            "relaypass_dispatch",
            "Launch a long-running gated tool asynchronously and return task_id/job_id immediately.",
            {
                "tool": (
                    "string",
                    "Target long-running tool to execute asynchronously.",
                    {"enum": sorted(DISPATCHABLE_TOOLS)},
                ),
                "arguments": ("object", "Argument object forwarded to the target tool."),
                "idempotency_key": (
                    "string",
                    "Optional caller-supplied key (1-128 printable non-whitespace chars) to deduplicate retried dispatches.",
                    {"minLength": 1, "maxLength": 128},
                ),
            },
            ("tool", "arguments"),
            _dispatch,
        ),
        (
            "relaypass_poll",
            "Fetch incremental phase events, live status, gate details, and bounded diff summary for a task or job.",
            {
                "task_id": ("string", "Async task_id (or job_id) to inspect."),
                "cursor": ("integer", "Last seen event sequence number; returns events after cursor.", {"default": 0, "minimum": 0}),
                "max_events": ("integer", "Maximum incremental events to return.", {"default": DEFAULT_MAX_EVENTS, "minimum": 1}),
                "max_diff_chars": ("integer", "Maximum diff characters to include.", {"default": DEFAULT_MAX_DIFF_CHARS, "minimum": 0}),
            },
            ("task_id",),
            _poll,
        ),
        (
            "relaypass_wait",
            f"Wait up to {int(MAX_WAIT_SECONDS)}s for new incremental events or task completion without tripping HTTP timeouts.",
            {
                "task_id": ("string", "Async task_id (or job_id) to wait on."),
                "cursor": ("integer", "Last seen event sequence number.", {"default": 0, "minimum": 0}),
                "max_wait_seconds": (
                    "number",
                    f"Bounded wait duration in seconds (0 < value <= {int(MAX_WAIT_SECONDS)}).",
                    {"default": DEFAULT_WAIT_SECONDS, "minimum": 0.01, "maximum": MAX_WAIT_SECONDS},
                ),
                "max_events": ("integer", "Maximum incremental events to return.", {"default": DEFAULT_MAX_EVENTS, "minimum": 1}),
                "max_diff_chars": ("integer", "Maximum diff characters to include.", {"default": DEFAULT_MAX_DIFF_CHARS, "minimum": 0}),
            },
            ("task_id",),
            _wait,
        ),
    )
    return async_specs + _context_tool_specs()
