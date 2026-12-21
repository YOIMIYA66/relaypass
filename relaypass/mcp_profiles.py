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
        {"name": item.get("name"), "inputSchema": item.get("inputSchema")}
        for item in ordered
    ]
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return {
        "version": version,
        "tool_profile": normalized,
        "tool_count": len(ordered),
        "tools_hash": hashlib.sha256(raw).hexdigest()[:16],
    }
