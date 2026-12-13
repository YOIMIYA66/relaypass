"""Vendor-neutral MCP workflow prompts for guarded relaypass delegation."""

from __future__ import annotations

import copy
from typing import Any

from .core import RelayError

_PROMPT_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "delegate-with-gates",
        "description": "Delegate implementation through relaypass with mechanical gates and explicit acceptance checks.",
        "arguments": [
            {"name": "cwd", "description": "Repository or working directory for the job.", "required": True},
            {"name": "backend", "description": "Headless backend to execute the job.", "required": True},
            {"name": "task", "description": "Implementation task and expected outcome.", "required": True},
            {"name": "allow", "description": "Optional glob restricting files the worker may change.", "required": False},
            {"name": "verify_cmd", "description": "Optional command that must pass before acceptance.", "required": False},
        ],
    },
    {
        "name": "independent-code-review",
        "description": "Request a zero-context, read-only review of a persisted relaypass job.",
        "arguments": [
            {"name": "job_id", "description": "Persisted relaypass job identifier.", "required": True},
            {"name": "reviewer_backend", "description": "Backend to perform the independent review.", "required": True},
        ],
    },
    {
        "name": "parallel-worktree-compare",
        "description": "Compare isolated worktree implementations and inspect overlaps before applying changes.",
        "arguments": [
            {"name": "cwd", "description": "Repository or working directory for the jobs.", "required": True},
            {"name": "task", "description": "Task each isolated implementation should complete.", "required": True},
            {"name": "backends", "description": "Optional comma-separated backends to compare.", "required": False},
        ],
    },
]


def list_prompt_definitions() -> list[dict[str, Any]]:
    return copy.deepcopy(_PROMPT_DEFINITIONS)


def _render_prompt(name: str, text: str) -> dict[str, Any]:
    definition = next(item for item in _PROMPT_DEFINITIONS if item["name"] == name)
    return {
        "description": definition["description"],
        "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
    }


def get_prompt(name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(name, str) or name not in {item["name"] for item in _PROMPT_DEFINITIONS}:
        raise RelayError("unknown_prompt", f"Unknown prompt: {name!r}")
    values = {} if arguments is None else arguments
    if not isinstance(values, dict):
        raise RelayError("invalid_args", "Prompt arguments must be an object")
    definition = next(item for item in _PROMPT_DEFINITIONS if item["name"] == name)
    known = {item["name"] for item in definition["arguments"]}
    for key, value in values.items():
        if key not in known:
            raise RelayError("invalid_args", f"Unknown argument {key!r} for prompt {name!r}")
        if not isinstance(value, str):
            raise RelayError("invalid_args", f"Prompt argument {key!r} must be a string")
    missing = [
        item["name"]
        for item in definition["arguments"]
        if item["required"] and item["name"] not in values
    ]
    if missing:
        raise RelayError("invalid_args", f"Missing required prompt arguments: {', '.join(missing)}")

    if name == "delegate-with-gates":
        allow = values.get("allow", "<allow-glob>")
        verify_cmd = values.get("verify_cmd", "<verify-command>")
        text = (
            f"Coordinate this task in {values['cwd']} using backend {values['backend']}: {values['task']}\n"
            "Invoke relaypass_cycle for an implement/review/fix workflow, or relaypass_start for one gated run. "
            f"Use allow=[{allow!r}] when an allow glob is supplied and verify_cmds=[{verify_cmd!r}] when a "
            "verification command is supplied; use <model> only as a placeholder when a model is needed. "
            "Keep the mechanical path, verification, and commit gates enabled. Inspect the job diff and "
            "verification results with relaypass_status and the job audit report. Do not invoke relaypass_accept "
            "until the diff is in scope and verification passes; otherwise request fixes and review again."
        )
    elif name == "independent-code-review":
        job_id = values["job_id"]
        text = (
            f"Perform a zero-context, read-only review of relaypass job {job_id} using "
            f"relaypass_review with job_id={job_id!r} and backend={values['reviewer_backend']!r}. "
            "Do not reuse implementation assumptions, edit files, apply patches, or accept the job; use <model> "
            f"only as a placeholder if a reviewer model is needed. Read relaypass://job/{job_id}/report and "
            "report concrete correctness, security, and regression findings with evidence."
        )
    else:
        backends = values.get("backends", "<backend-a>, <backend-b>")
        text = (
            f"Compare implementations of this task in {values['cwd']}: {values['task']}\n"
            f"Run a separate relaypass_start job for each backend in {backends}, with worktree=True and an "
            "independent working directory; use <model> only as a placeholder when a model is needed. "
            "After all jobs finish, invoke relaypass_apply with check_overlaps=True and their job_ids, then "
            "inspect each relaypass://job/<job_id>/report, diff, and verification result. Compare the isolated "
            "outcomes and resolve overlapping paths before applying or accepting any candidate."
        )
    return _render_prompt(name, text)
