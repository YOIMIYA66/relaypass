"""Vendor-neutral MCP tool profiles and deterministic catalog fingerprinting."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .core import RelayError

DEFAULT_TOOL_PROFILE = "full"

HUB_REVIEW_TOOLS: frozenset[str] = frozenset({
    "relaypass_repo_status",
    "relaypass_repo_diff",
    "relaypass_repo_read",
    "relaypass_thread_create",
    "relaypass_thread_list",
    "relaypass_thread_get",
    "relaypass_thread_update",
    "relaypass_post_message",
    "relaypass_inbox",
    "relaypass_artifact_put",
    "relaypass_artifact_get",
    "relaypass_artifact_list",
    "relaypass_decisions",
    "relaypass_submit_decision",
    "relaypass_submit_review",
    "relaypass_request_revision",
})

TOOL_PROFILES: dict[str, frozenset[str] | None] = {
    DEFAULT_TOOL_PROFILE: None,
    "hub-review": HUB_REVIEW_TOOLS,
}
TOOL_PROFILE_NAMES: tuple[str, ...] = tuple(TOOL_PROFILES)

# Explicit MCP 2025-03-26 ToolAnnotations classification; unknown tools fail closed.
_READ_ONLY_TOOLS: frozenset[str] = frozenset({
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
_IDEMPOTENT_WRITE_TOOLS: frozenset[str] = frozenset({
    "relaypass_submit_decision",
    "relaypass_thread_update",
    "relaypass_submit_review",
    "relaypass_request_revision",
})
_NON_IDEMPOTENT_WRITE_TOOLS: frozenset[str] = frozenset({
    "relaypass_thread_create",
    "relaypass_post_message",
    "relaypass_artifact_put",
    "relaypass_request_decision",
    "relaypass_approve",
    "relaypass_reserve_files",
})
_DESTRUCTIVE_LOCAL_TOOLS: frozenset[str] = frozenset({
    "relaypass_apply",
    "relaypass_accept",
    "relaypass_revert",
    "relaypass_cancel",
    "relaypass_prune",
})
_OPEN_WORLD_REVIEW_TOOLS: frozenset[str] = frozenset({"relaypass_review"})
_OPEN_WORLD_EXECUTION_TOOLS: frozenset[str] = frozenset({
    "relaypass_start",
    "relaypass_reply",
    "relaypass_cycle",
    "relaypass_flow_run",
    "relaypass_dispatch",
})


def tool_annotations_for(name: str) -> dict[str, bool]:
    """Return fresh MCP ToolAnnotations for `name`, failing closed for unknown tools."""
    if name in _READ_ONLY_TOOLS:
        return {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
    if name in _IDEMPOTENT_WRITE_TOOLS:
        return {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
    if name in _NON_IDEMPOTENT_WRITE_TOOLS:
        return {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}
    if name in _DESTRUCTIVE_LOCAL_TOOLS:
        return {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False}
    if name in _OPEN_WORLD_REVIEW_TOOLS:
        return {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}
    if name in _OPEN_WORLD_EXECUTION_TOOLS:
        return {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True}
    return {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True}


def normalize_tool_profile(profile: str | None) -> str:
    """Validate and normalize an MCP tool profile name (fail-closed)."""
    if profile is None:
        return DEFAULT_TOOL_PROFILE
    if not isinstance(profile, str):
        raise RelayError("invalid_args", f"tool_profile must be a string (got {type(profile).__name__})")
    normalized = profile.strip().lower()
    if normalized not in TOOL_PROFILES:
        expected = ", ".join(TOOL_PROFILE_NAMES)
        raise RelayError("invalid_args", f"Unknown tool profile {profile!r}; expected one of: {expected}")
    return normalized


def allowed_tools_for_profile(profile: str | None) -> frozenset[str] | None:
    """Return the allowed tool name set for `profile`, or `None` when unrestricted (`full`)."""
    return TOOL_PROFILES[normalize_tool_profile(profile)]


def filter_tool_definitions(tools: list[dict[str, Any]], profile: str | None) -> list[dict[str, Any]]:
    """Filter `tools/list` definitions to the active tool profile."""
    allowed = allowed_tools_for_profile(profile)
    if allowed is None:
        return list(tools)
    return [tool for tool in tools if tool.get("name") in allowed]


def tool_catalog_snapshot(
    tools: list[dict[str, Any]],
    *,
    version: str,
    profile: str | None = None,
) -> dict[str, Any]:
    """Build a deterministic, non-secret summary of the exported MCP tool catalog."""
    normalized = normalize_tool_profile(profile)
    filtered = filter_tool_definitions(tools, normalized)
    ordered = sorted(filtered, key=lambda item: str(item.get("name", "")))
    canonical = [
        {
            "name": item.get("name"),
            "description": item.get("description"),
            "inputSchema": item.get("inputSchema"),
            "annotations": item.get("annotations"),
        }
        for item in ordered
    ]
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return {
        "version": version,
        "tool_profile": normalized,
        "tool_count": len(ordered),
        "tools_hash": hashlib.sha256(raw).hexdigest()[:16],
    }
