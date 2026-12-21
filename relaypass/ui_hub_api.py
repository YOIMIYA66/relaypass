"""Authenticated Workbench projections. Never send Hub payloads, blob paths or tunnel profiles."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from .core import RelayError
from .hub_store import COLLAB_STATES, HubStore, _approval_dict, _decision_dict
from .mcp_policy import load_allowed_roots_file
from .mcp_repo_tools import redact_secrets
from .process import file_lock
from .store import JobStore
from .tunnel import _status
from .ui_api import _int_range, _ticket_row, build_ui_thread
from .validate import _is_link_or_junction

_FIELDS: dict[str, set[str]] = {
    "threads": {"query", "cwd", "state", "include_archived", "limit"},
    "thread": {"messages_limit"},
    "artifact": {"offset", "max_chars"},
    "inbox": {"status"},
    "tunnel": set(),
}
_SECRET_LINE = re.compile(r"""(?im)^.*?(?:bearer[ \t]+|(?:password|token|secret|api[_-]?key)["']?[ \t]*[:=]).*$""")
_ARTIFACT = (
    "artifact_id",
    "thread_id",
    "kind",
    "name",
    "encoding",
    "mime_type",
    "size_bytes",
    "sha256",
    "summary",
    "created_by",
    "created_at",
)
_MESSAGE = (
    "message_id",
    "seq",
    "thread_id",
    "sender",
    "recipient",
    "role",
    "kind",
    "body",
    "artifact_refs",
    "created_at",
)


def _redact(value: str) -> str:
    if "PRIVATE KEY-----" in value or "[REDACTED:private_key]" in value:
        return "[REDACTED:private_key]"
    return redact_secrets(_SECRET_LINE.sub("[REDACTED]", value))[0]


def _safe(value: Any) -> Any:
    if isinstance(value, str):
        return _redact(value)
    if isinstance(value, list):
        return [_safe(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _safe(item) for key, item in value.items() if key not in ("payload", "metadata", "storage_relpath")
        }
    return value


def _project(row: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: _safe(row[key]) for key in keys if key in row}


def _params(view: str, query: str) -> dict[str, str]:
    if len(query) > 4096 or re.search(r"%(?![0-9a-fA-F]{2})", query):
        raise RelayError("invalid_args", "Malformed or excessive query.")
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=5)
    except ValueError as exc:
        raise RelayError("invalid_args", "Malformed query.") from exc
    data = dict(pairs)
    if len(data) != len(pairs) or data.keys() - _FIELDS[view] or any("\0" in v for v in data.values()):
        raise RelayError("invalid_args", "Invalid or repeated query field.")
    return data


def _number(data: dict[str, str], key: str, default: int, minimum: int, maximum: int) -> int:
    raw = data.get(key, str(default))
    if not re.fullmatch("[0-9]{1,9}", raw):
        raise RelayError("invalid_args", f"Invalid {key}.")
    return _int_range(key, int(raw), minimum, maximum)


def _name(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").split("/")[-1]


def _tunnel_safe(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    for item in (
        directory,
        *(directory / name for name in ("profile.json", "tunnel.pid", "health-url.txt", "projects.txt")),
    ):
        if _is_link_or_junction(item):
            return False
        if os.path.lexists(item):
            stat = item.lstat()
            if getattr(stat, "st_file_attributes", 0) & 0x400:
                return False
            if item != directory and (not item.is_file() or stat.st_nlink != 1 or stat.st_size > 2_097_152):
                return False
    return True


def build_ui_tunnel(store: JobStore) -> dict[str, Any]:
    d = store.root / "tunnel"
    empty: dict[str, Any] = dict(
        configured=False, ready=False, pid_alive=None, task="unavailable", roots=[], roots_valid=False
    )
    try:
        if not _tunnel_safe(d):
            return empty
        status = _status(d)
        roots = [{"path": _redact(p), "name": _name(_redact(p)), "exists": Path(p).is_dir()} for p in status["roots"]]
        task = status["task"]
        allowed = ("running", "ready", "queued", "disabled", "unknown", "unsupported", "missing")
        return dict(
            configured=(d / "profile.json").is_file(),
            ready=status["ready"],
            pid_alive=status["pid_alive"],
            task=task if task.lower() in allowed else "unavailable",
            roots=roots,
            roots_valid=status["roots_valid"],
        )
    except (ValueError, OSError, OverflowError, RelayError):
        return empty


def _repos(store: JobStore, hub: HubStore) -> list[dict[str, str]]:
    paths: set[str] = set()
    d = store.root / "tunnel"
    try:
        if _tunnel_safe(d):
            paths.update(str(path) for path in load_allowed_roots_file(d / "projects.txt"))
    except (OSError, RelayError):
        pass
    paths.update(
        row[0]
        for row in hub._fetch_all(
            "SELECT DISTINCT cwd FROM threads WHERE cwd IS NOT NULL AND cwd != '' ORDER BY cwd LIMIT 1000", ()
        )
    )
    return [{"path": _redact(p), "name": _name(_redact(p))} for p in sorted(paths)]


def build_ui_threads(store: JobStore, hub: HubStore, params: dict[str, str]) -> dict[str, Any]:
    state = params.get("state")
    archived = params.get("include_archived", "0")
    if archived not in ("0", "1") or (state is not None and state not in COLLAB_STATES):
        raise RelayError("invalid_args", "Invalid state or archive filter.")
    rows = hub.list_threads(
        query=params.get("query") or None,
        cwd=params.get("cwd") or None,
        state=state,
        include_archived=archived == "1",
        include_counts=True,
        limit=_number(params, "limit", 50, 1, 200),
    )
    threads = []
    for row in rows:
        summary = _project(
            row,
            (
                "thread_id",
                "title",
                "goal",
                "state",
                "cwd",
                "job_id",
                "created_at",
                "updated_at",
                "archived",
                "archived_at",
                "messages_count",
                "artifacts_count",
                "pending_decisions",
                "pending_approvals",
            ),
        )
        summary["repo_name"] = _name(summary.get("cwd") or "")
        threads.append(summary)
    return {"threads": threads, "repos": _repos(store, hub)}


def build_thread_detail(store: JobStore, hub: HubStore, ident: str, limit: int) -> dict[str, Any]:
    detail = build_ui_thread(store, hub, ident)
    page = hub.list_inbox(thread_id=ident, cursor=max(0, detail["messages_count"] - limit), limit=limit)
    cursor = page["next_cursor"]
    detail.update(
        messages=[_project(row, _MESSAGE) for row in page["messages"]],
        artifacts=[_project(row, _ARTIFACT) for row in hub.list_artifacts(ident)],
        next_cursor=cursor,
        wakeup_prompt=f"Read relaypass_thread_get for {ident} and relaypass_inbox(thread_id='{ident}', cursor={cursor}).",
    )
    return {key: _safe(value) for key, value in detail.items()}


def build_ui_artifact(hub: HubStore, ident: str, offset: int, maximum: int) -> dict[str, Any]:
    meta, blob = hub.read_artifact(ident)
    # Scan before slicing so a caller cannot use offsets to reveal part of a token.
    # Binary blobs cannot be reliably scrubbed. Only show verified metadata for them.
    preview = meta["encoding"] == "utf-8"
    original = blob.decode("utf-8") if preview else ""
    text = _redact(original)
    if offset > len(text):
        raise RelayError("invalid_args", "Offset exceeds preview length.")
    content = text[offset : offset + maximum]
    end = offset + len(content)
    return {
        **_project(meta, _ARTIFACT),
        "content": content,
        "offset": offset,
        "next_offset": end,
        "truncated": end < len(text),
        "sha256_verified": True,
        "preview_available": preview,
        "redacted": text != original,
    }


def build_ui_inbox(hub: HubStore, status: str) -> dict[str, Any]:
    if status not in ("pending", "resolved", "all"):
        raise RelayError("invalid_args", "Unknown inbox status.")
    tickets: list[tuple[str, dict[str, Any]]] = []
    if status in ("pending", "all"):
        tickets.extend(("decision", row) for row in hub.list_decisions(status="pending", limit=50))
        tickets.extend(("approval", row) for row in hub.list_approvals(status="pending", limit=50))
    if status in ("resolved", "all"):
        # Rank history by resolution time, including older tickets decided recently.
        decisions = hub._fetch_all(
            "SELECT * FROM decisions WHERE status='resolved' ORDER BY resolved_at DESC, rowid DESC LIMIT 50", ()
        )
        approvals = hub._fetch_all(
            "SELECT * FROM approvals WHERE status IN ('approved','rejected') ORDER BY decided_at DESC, rowid DESC LIMIT 50",
            (),
        )
        tickets.extend(("decision", _decision_dict(row)) for row in decisions)
        tickets.extend(("approval", _approval_dict(row)) for row in approvals)
    rows = []
    for kind, raw in tickets:
        row = _ticket_row(raw, kind)
        row.update(_project(raw, ("decision", "decision_note", "rationale", "decided_by", "resolved_at", "decided_at")))
        rows.append(_safe(row))
    rows.sort(key=lambda r: r.get("resolved_at") or r.get("decided_at") or r["created_at"], reverse=True)
    return {"inbox": rows, "status": status}


def hub_view(store: JobStore, hub: HubStore, view: str, query: str, ident: str = "") -> dict[str, Any]:
    params = _params(view, query)
    if view == "threads":
        return build_ui_threads(store, hub, params)
    if view == "thread":
        return build_thread_detail(store, hub, ident, _number(params, "messages_limit", 100, 1, 200))
    if view == "artifact":
        return build_ui_artifact(
            hub,
            ident,
            _number(params, "offset", 0, 0, 4_194_304),
            _number(params, "max_chars", 40000, 1, 100000),
        )
    if view == "inbox":
        return build_ui_inbox(hub, params.get("status", "pending"))
    return build_ui_tunnel(store)


def thread_action(hub: HubStore, ident: str, verb: str, body: dict[str, Any]) -> dict[str, Any]:
    if verb == "archive" and isinstance(body.get("archived"), bool):
        row = hub.update_thread(ident, archived=body["archived"], actor="local_user")
    elif verb == "state" and body.get("state") in ("open", "closed"):
        row = hub.update_thread(ident, state=body["state"], actor="local_user")
    elif verb == "close-archive" and not body:
        row = hub.update_thread(ident, state="closed", archived=True, actor="local_user")
    else:
        raise RelayError("invalid_args", "Expected an archive boolean or an open/closed state.")
    return _project(row, ("thread_id", "state", "archived", "archived_at", "updated_at"))


_PRUNE_FIELDS = frozenset({"older_than_days", "cwd", "dry_run", "close"})


def prune_threads_action(store: JobStore, hub: HubStore, body: dict[str, Any]) -> dict[str, Any]:
    if body.keys() - _PRUNE_FIELDS:
        raise RelayError("invalid_args", "Unexpected prune fields.")
    days = body.get("older_than_days", 7)
    if isinstance(days, bool) or not isinstance(days, int) or days < 1 or days > 3650:
        raise RelayError("invalid_args", "older_than_days must be an integer between 1 and 3650.")
    dry_run = body.get("dry_run", False)
    close = body.get("close", True)
    if type(dry_run) is not bool or type(close) is not bool:
        raise RelayError("invalid_args", "dry_run and close must be booleans.")
    raw_cwd = body.get("cwd")
    if raw_cwd is not None and not isinstance(raw_cwd, str):
        raise RelayError("invalid_args", "cwd must be a string.")
    cwd = raw_cwd.strip() if isinstance(raw_cwd, str) and raw_cwd.strip() else None
    with file_lock(store.lock_path):
        try:
            active_ids = set(store._read_active_unlocked())
        except OSError as exc:
            raise RelayError("active_slots_unreadable", f"Cannot read active slots: {exc}") from exc
        result = hub.prune_threads(
            older_than_days=days,
            cwd=cwd,
            close=close,
            dry_run=dry_run,
            actor="local_user",
            exclude_job_ids=active_ids,
        )
    return {key: _safe(value) for key, value in result.items()}
