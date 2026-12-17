"""MCP definitions for immutable Hub artifacts and editable thread properties."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .hub_artifacts import KINDS
from .hub_store import COLLAB_STATES, HubStore
from .store import JobStore

ToolSpec = tuple[str, str, dict[str, tuple[Any, ...]], tuple[str, ...], Callable[..., dict[str, Any]]]
READ_TOOLS = frozenset({"relaypass_artifact_get", "relaypass_artifact_list"})
WRITE_TOOLS = frozenset({"relaypass_artifact_put", "relaypass_thread_update"})
_THREAD = ("string", "Existing Hub thread ID.")
_OFFSET = ("integer", "Zero-based offset.", {"default": 0, "minimum": 0})


def _put(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return HubStore(store.root).put_artifact(**args)


def _get(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return HubStore(store.root).get_artifact(**args)


def _list(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    rows = HubStore(store.root).list_artifacts(**args)
    return {"artifacts": rows, "count": len(rows)}


def _update(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return HubStore(store.root).update_thread(**args)


def artifact_specs() -> tuple[ToolSpec, ...]:
    return (
        ("relaypass_artifact_put", "Publish up to 2 MiB. Send ordered chunks with identical metadata and key.", {
            "thread_id": _THREAD,
            "name": ("string", "Safe relative display label, never an output path."),
            "content": ("string", "One chunk of at most 512 KiB decoded. Encode each part separately."),
            "kind": ("string", "Artifact category.", {"enum": list(KINDS), "default": "file"}),
            "encoding": ("string", "Wire encoding.", {"enum": ["utf-8", "base64"], "default": "utf-8"}),
            "mime_type": ("string", "Media type.", {"default": "application/octet-stream"}),
            "summary": ("string", "Short public summary.", {"default": ""}),
            "created_by": ("string", "Author.", {"default": "coordinator"}),
            "metadata": ("object", "Optional structured metadata."),
            "expected_sha256": ("string", "Hex SHA-256 of the full decoded artifact."),
            "idempotency_key": ("string", "Unique per upload in this thread. Required for multiple parts."),
            "part_index": ("integer", "Zero-based part.", {"minimum": 0, "maximum": 1023, "default": 0}),
            "total_parts": ("integer", "Number of parts.", {"minimum": 1, "maximum": 1024, "default": 1}),
        }, ("thread_id", "name", "content"), _put),
        ("relaypass_artifact_get", "Verify the full blob and return a character slice.", {
            "artifact_id": ("string", "Published artifact ID."),
            "offset": _OFFSET,
            "max_chars": ("integer", "Character cap.", {"default": 40000, "minimum": 1, "maximum": 100000}),
        }, ("artifact_id",), _get),
        ("relaypass_artifact_list", "List published metadata, newest first.", {
            "thread_id": _THREAD,
            "offset": _OFFSET,
            "limit": ("integer", "Result cap.", {"default": 100, "minimum": 1, "maximum": 200}),
        }, ("thread_id",), _list),
        ("relaypass_thread_update", "Edit thread properties, close, reopen or archive.", {
            "thread_id": _THREAD,
            "state": ("string", "Collaboration state.", {"enum": sorted(COLLAB_STATES)}),
            "archived": ("boolean", "Hide from default lists. False restores visibility."),
            "title": ("string", "New title."),
            "goal": ("string", "Replacement goal."),
            "actor": ("string", "Actor making the change.", {"default": "coordinator"}),
        }, ("thread_id",), _update),
    )
