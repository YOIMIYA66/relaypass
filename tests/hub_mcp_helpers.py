"""Tests for Collaboration Hub & External Reviewer MCP tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any


from relaypass.core import RelayError, utc_now
from relaypass.hub_store import (
    HubStore,
)
from relaypass.mcp_hub_tools import (
    build_hub_tool_specs,
)
from relaypass.store import JobStore


def _job_store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "state")


def _hub(store: JobStore) -> HubStore:
    return HubStore(store.root)


def _spec_map() -> dict[str, Any]:
    return {spec[0]: spec for spec in build_hub_tool_specs()}


def _call(store: JobStore, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    _name, _desc, properties, required, handler = _spec_map()[name]
    raw = arguments or {}
    filled: dict[str, Any] = {}
    for key, value in raw.items():
        if key in properties and value is not None:
            filled[key] = value
    for key, prop in properties.items():
        extra = prop[2] if len(prop) > 2 else {}
        filled.setdefault(key, extra.get("default"))
    for key in required:
        if filled.get(key) is None:
            raise RelayError("invalid_args", f"{name}: missing required argument(s) {[key]}")
    return handler(store, filled)


def _create_job(
    store: JobStore,
    *,
    job_id: str = "job-test-1",
    state: str = "awaiting_review",
    **extra: Any,
) -> str:
    job: dict[str, Any] = {
        "job_id": job_id,
        "state": state,
        "cwd": str(store.root),
        "role": "worker",
        "backend": "fake",
        "model": "model-a",
        "created_at": utc_now(),
        "updated_at": utc_now(),
    }
    job.update(extra)
    store.create_job(job)
    return job_id


def _patch_path(store: JobStore, job_id: str) -> Path:
    path = store.job_dir(job_id) / "changes.patch"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path
