"""MCP decision tool handlers, summaries, and specs for the Collaboration Hub."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .core import RelayError
from .hub_decisions import validate_commit_sha, validate_scope_paths
from .hub_review import build_decision_context_packet
from .hub_store import COLLAB_STATES, DECISION_STATES, MESSAGE_KINDS, MESSAGE_ROLES, HubStore
from .hub_workbench import build_decision_review_prompt, build_handoff_prompt
from .mcp_decision_git import resolve_commit_oid, validate_repo_scope_paths, verify_decision_git_target
from .mcp_policy import canonicalize_under_roots
from .mcp_repo_tools import resolve_head
from .store import JobStore

Property = tuple[Any, ...]
ToolSpec = tuple[str, str, dict[str, Property], tuple[str, ...], Callable[..., dict[str, Any]]]

_COLLAB_STATE_ENUM = sorted(COLLAB_STATES)
_MESSAGE_ROLE_ENUM = sorted(MESSAGE_ROLES)
_MESSAGE_KIND_ENUM = sorted(MESSAGE_KINDS)
_DECISION_STATE_ENUM = sorted(DECISION_STATES)
_STRINGS_ARRAY = {"items": {"type": "string"}}


def _arg(args: dict[str, Any], key: str, default: Any = None) -> Any:
    value = args.get(key)
    return default if value is None else value


def _hub(store: JobStore) -> HubStore:
    return HubStore(store.root)


def _load_and_check_job_roots(
    store: JobStore, job_id: str, allowed_roots: tuple[Path, ...]
) -> dict[str, Any]:
    if not isinstance(job_id, str) or not job_id.strip():
        raise RelayError("policy_denied", "Cannot verify allowed_roots for invalid job_id")
    try:
        job = store.load_job(job_id)
    except RelayError as exc:
        if exc.code == "policy_denied":
            raise
        raise RelayError(
            "policy_denied", f"Cannot verify allowed_roots for job {job_id}: {exc.message}"
        ) from exc
    except (OSError, ValueError) as exc:
        raise RelayError("policy_denied", f"Cannot verify allowed_roots for job {job_id}: {exc}") from exc
    if not isinstance(job, dict):
        raise RelayError("policy_denied", f"Cannot verify allowed_roots for job {job_id}: invalid job metadata")
    checked = False
    for field in ("source_cwd", "cwd"):
        value = job.get(field)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise RelayError("policy_denied", f"Cannot verify allowed_roots for job {job_id}: invalid {field}")
        canonicalize_under_roots(
            value, allowed_roots, label=f"job {job_id} {field}", allow_missing_leaf=True
        )
        checked = True
    if not checked:
        raise RelayError(
            "policy_denied", f"Cannot verify allowed_roots for job {job_id}: missing source_cwd and cwd"
        )
    return job


def _resolve_verified_cwd(
    raw_cwd: str | None, *, explicit: bool, allowed_roots: tuple[Path, ...]
) -> Path | None:
    if not raw_cwd:
        return None
    if allowed_roots:
        label = "cwd" if explicit else "thread cwd"
        return canonicalize_under_roots(raw_cwd, allowed_roots, label=label)
    return Path(raw_cwd).expanduser()


def _request_decision(
    store: JobStore, args: dict[str, Any], *, allowed_roots: tuple[Path, ...] = ()
) -> dict[str, Any]:
    hub = _hub(store)
    thread_id = args["thread_id"]
    thread = hub.get_thread(thread_id, include_details=False)
    resolved_job_id = args.get("job_id") or thread.get("job_id")
    resolved_cwd = args.get("cwd") or thread.get("cwd")
    review_target = validate_commit_sha(args.get("review_target"), "review_target")
    raw_scope = args.get("scope_paths")
    scope_paths = validate_scope_paths(raw_scope, "scope_paths") if raw_scope is not None else None
    verified_job: dict[str, Any] | None = None
    if resolved_job_id and allowed_roots:
        verified_job = _load_and_check_job_roots(store, resolved_job_id, allowed_roots)
    cwd_path: Path | None = None
    if review_target is not None or scope_paths is not None:
        if not resolved_cwd:
            raise RelayError("invalid_args", "review_target/scope_paths requires cwd on the call or owning thread")
        cwd_path = _resolve_verified_cwd(
            resolved_cwd, explicit=bool(args.get("cwd")), allowed_roots=allowed_roots
        )
        assert cwd_path is not None
        if review_target is not None:
            review_target = resolve_commit_oid(cwd_path, review_target, "review_target")
        if scope_paths is not None:
            scope_paths = validate_repo_scope_paths(cwd_path, scope_paths)
    context_packet = _arg(args, "context_packet", "")
    diff_excerpt = _arg(args, "diff_excerpt", "")
    auto_context = _arg(args, "auto_context", True)
    if auto_context and (not context_packet or not diff_excerpt) and (resolved_job_id or resolved_cwd):
        if cwd_path is None and resolved_cwd:
            cwd_path = _resolve_verified_cwd(
                resolved_cwd, explicit=bool(args.get("cwd")), allowed_roots=allowed_roots
            )
        packet = build_decision_context_packet(
            store,
            job_id=resolved_job_id or None,
            job=verified_job,
            cwd=cwd_path,
            extra_context=context_packet,
        )
        if not context_packet:
            context_packet = packet["context_packet"]
        if not diff_excerpt:
            diff_excerpt = packet["diff_excerpt"]
    decision = hub.request_decision(
        thread_id,
        question=args["question"],
        requested_by=_arg(args, "requested_by", "implementer"),
        options=args.get("options"),
        context_packet=context_packet,
        diff_excerpt=diff_excerpt,
        job_id=resolved_job_id or None,
        decision_id=args.get("decision_id"),
        supersede_decision_ids=args.get("supersede_decision_ids"),
        review_target=review_target,
        scope_paths=scope_paths,
    )
    prompt = build_handoff_prompt("decision", decision["decision_id"], thread_id)
    review_prompt = build_decision_review_prompt(
        decision["decision_id"],
        thread_id,
        cwd=resolved_cwd,
        review_target=decision.get("review_target"),
        scope_paths=decision.get("scope_paths") or None,
        authorize_writeback=True,
    )
    return {**decision, "handoff_prompt": prompt, "review_prompt": review_prompt}


def _row_scope_paths(row: sqlite3.Row) -> list[str]:
    raw = row["scope_paths_json"] if "scope_paths_json" in row.keys() else "[]"
    if not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return [item for item in parsed if isinstance(item, str)] if isinstance(parsed, list) else []


def _submit_decision(
    store: JobStore, args: dict[str, Any], *, allowed_roots: tuple[Path, ...] = ()
) -> dict[str, Any]:
    hub = _hub(store)
    expected_head = validate_commit_sha(args.get("expected_head"), "expected_head")
    review_target = validate_commit_sha(args.get("review_target"), "review_target")
    raw_scope = args.get("scope_paths")
    scope_paths = validate_scope_paths(raw_scope, "scope_paths") if raw_scope is not None else None
    git_check: dict[str, Any] = {
        "verified_head": None,
        "verified_review_target": None,
        "head_verification_mode": None,
        "verified_scope_paths": [],
    }

    def _check_git_target(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        ticket_target = row["review_target"] if "review_target" in row.keys() else None
        ticket_scope = _row_scope_paths(row)
        if expected_head is None and review_target is None and ticket_target is None:
            if scope_paths is not None:
                raise RelayError("invalid_args", "scope_paths requires review_target or expected_head")
            return
        raw_cwd = args.get("cwd")
        label = "cwd"
        if not raw_cwd:
            trow = conn.execute(
                "SELECT cwd FROM threads WHERE thread_id=?", (row["thread_id"],)
            ).fetchone()
            raw_cwd = trow["cwd"] if trow is not None else None
            label = "thread cwd"
        if not raw_cwd:
            if review_target is None and ticket_target is None and scope_paths is None:
                raise RelayError("invalid_args", "expected_head requires cwd on the call or owning thread")
            raise RelayError("invalid_args", "expected_head/review_target requires cwd on the call or owning thread")
        if allowed_roots:
            target_dir = canonicalize_under_roots(raw_cwd, allowed_roots, label=label)
        else:
            target_dir = Path(raw_cwd).expanduser()
        verified = verify_decision_git_target(
            target_dir,
            expected_head=expected_head,
            review_target=review_target,
            ticket_review_target=ticket_target,
            scope_paths=scope_paths,
            ticket_scope_paths=ticket_scope or None,
            head_resolver=resolve_head,
        )
        git_check.update(verified)

    result = hub.submit_decision(
        args["decision_id"],
        decision=args["decision"],
        decided_by=_arg(args, "decided_by", "architect"),
        rationale=_arg(args, "rationale", ""),
        must_preserve=args.get("must_preserve"),
        next_state=_arg(args, "next_state", "planning"),
        message_body=args.get("message_body"),
        message_sender=args.get("message_sender"),
        message_role=_arg(args, "message_role", "reviewer"),
        message_kind=_arg(args, "message_kind", "review"),
        artifact_refs=args.get("artifact_refs"),
        idempotency_key=args.get("idempotency_key"),
        cancel_decision_ids=args.get("cancel_decision_ids"),
        pre_resolve_check=_check_git_target,
    )
    result.update(git_check)
    return result


def _decisions(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    hub = _hub(store)
    decision_id = args.get("decision_id")
    if decision_id:
        return {"decision": hub.get_decision(decision_id)}
    items = hub.list_decisions(
        thread_id=args.get("thread_id"),
        status=args.get("status"),
        limit=_arg(args, "limit", 50),
    )
    return {"decisions": items, "count": len(items)}


def _decision_brief(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "decision_id": item["decision_id"],
        "status": item["status"],
        "decision": item.get("decision"),
        "decided_by": item.get("decided_by"),
        "resolved_at": item.get("resolved_at"),
        "message_id": item.get("message_id"),
    }


def build_decision_summary(hub: HubStore, thread: dict[str, Any]) -> dict[str, Any]:
    thread_id = thread["thread_id"]
    pending = hub.list_decisions(thread_id=thread_id, status="pending", limit=50)
    pending_count = int(thread.get("pending_decisions", len(pending)))
    decisions = thread.get("decisions") or []
    latest = decisions[0] if decisions else None
    latest_resolved = hub.latest_resolved_decision(thread_id)
    return {
        "thread_state": thread["state"],
        "pending_count": pending_count,
        "pending_decision_ids": [item["decision_id"] for item in pending],
        "pending_decision_ids_truncated": pending_count > len(pending),
        "latest_decision": _decision_brief(latest) if latest else None,
        "latest_resolved_decision": _decision_brief(latest_resolved) if latest_resolved else None,
    }


def _request_decision_spec() -> ToolSpec:
    return (
        "relaypass_request_decision",
        "Request a structured decision from an architect with an optional auto-built context packet.",
        {
            "thread_id": ("string", "Thread identifier for the decision."),
            "question": ("string", "Decision question to resolve."),
            "requested_by": ("string", "Actor requesting the decision.", {"default": "implementer"}),
            "options": ("array", "Optional candidate options.", _STRINGS_ARRAY),
            "context_packet": ("string", "Explicit context packet text.", {"default": ""}),
            "diff_excerpt": ("string", "Explicit diff excerpt text.", {"default": ""}),
            "job_id": ("string", "Optional job identifier; inherits from thread when omitted."),
            "cwd": ("string", "Optional working directory; inherits from thread when omitted."),
            "auto_context": (
                "boolean",
                "Automatically build a redacted context packet and diff from the job or cwd.",
                {"default": True},
            ),
            "decision_id": ("string", "Optional caller-supplied decision identifier."),
            "supersede_decision_ids": (
                "array",
                "Optional pending decision IDs on the same thread to cancel atomically as superseded.",
                _STRINGS_ARRAY,
            ),
            "review_target": (
                "string",
                "Optional git commit SHA (7-40 hex chars) pinned as the reviewed commit for scoped writeback "
                "verification.",
            ),
            "scope_paths": (
                "array",
                "Optional repository-relative file or directory paths defining the review scope; permits atomic "
                "writeback if unrelated commits advance HEAD while scoped paths have zero diff.",
                _STRINGS_ARRAY,
            ),
        },
        ("thread_id", "question"),
        _request_decision,
    )


def _submit_decision_spec() -> ToolSpec:
    return (
        "relaypass_submit_decision",
        "Atomically resolve a pending decision in one transaction (posting the detailed review via message_body, "
        "verifying expected_head or scoped review_target/scope_paths, cancelling superseded same-thread tickets, "
        "and propagating must_preserve invariants) and return writeback_verified=true with persisted decision_id, "
        "message_id, thread_state, verified_head, verified_review_target, and head_verification_mode. "
        "Use this to complete authorized decision reviews in a single writeback call without falling back to "
        "non-atomic relaypass_post_message when unrelated commits advance HEAD.",
        {
            "decision_id": ("string", "Identifier of the pending decision."),
            "decision": ("string", "Chosen decision text."),
            "decided_by": ("string", "Actor resolving the decision.", {"default": "architect"}),
            "rationale": ("string", "Optional rationale text.", {"default": ""}),
            "must_preserve": ("array", "Invariants to preserve across rework.", _STRINGS_ARRAY),
            "next_state": (
                "string",
                "Thread state once no pending decisions remain.",
                {"enum": _COLLAB_STATE_ENUM, "default": "planning"},
            ),
            "message_body": (
                "string",
                "Optional detailed review or decision message to post atomically to the owning thread "
                "in the same transaction.",
            ),
            "message_sender": (
                "string",
                "Optional sender identity for the atomic thread message; defaults to decided_by.",
            ),
            "message_role": (
                "string",
                "Sender role for the atomic thread message.",
                {"enum": _MESSAGE_ROLE_ENUM, "default": "reviewer"},
            ),
            "message_kind": (
                "string",
                "Message kind for the atomic thread message.",
                {"enum": _MESSAGE_KIND_ENUM, "default": "review"},
            ),
            "artifact_refs": (
                "array",
                "Optional artifact references attached to the atomic thread message.",
                _STRINGS_ARRAY,
            ),
            "idempotency_key": (
                "string",
                "Optional idempotency key (1-128 printable non-whitespace chars) enabling safe retried writeback.",
            ),
            "cancel_decision_ids": (
                "array",
                "Optional pending decision IDs on the same thread to cancel atomically alongside this resolution.",
                _STRINGS_ARRAY,
            ),
            "expected_head": (
                "string",
                "Optional expected live git HEAD commit SHA (7-40 hex chars) verified against the thread/cwd repo "
                "before initial resolution; when paired with scope_paths (or a ticket-pinned review_target and "
                "scope_paths), unrelated forward commits are verified mechanically for zero diff on scoped paths; "
                "idempotent replays skip Git verification and return verified_head=null.",
            ),
            "review_target": (
                "string",
                "Optional reviewed git commit SHA (7-40 hex chars) kept distinct from live HEAD; verified "
                "fail-closed against live HEAD directly or via zero diff across scope_paths when review_target is "
                "an ancestor of live HEAD.",
            ),
            "scope_paths": (
                "array",
                "Optional repository-relative paths verified for zero committed and working-tree diff between "
                "review_target/expected_head and live HEAD (must cover any ticket-pinned scope_paths).",
                _STRINGS_ARRAY,
            ),
            "cwd": (
                "string",
                "Optional git repository directory for expected_head/review_target verification; defaults to the "
                "owning thread cwd.",
            ),
        },
        ("decision_id", "decision"),
        _submit_decision,
    )


def _decisions_spec() -> ToolSpec:
    return (
        "relaypass_decisions",
        "Inspect one decision ticket or list decision tickets filtered by thread or status. When reviewing a "
        "pending decision ticket with user authorization to write back (unless explicitly asked for read-only "
        "review), complete the review via relaypass_submit_decision with message_body, idempotency_key, and "
        "review_target/scope_paths (or expected_head).",
        {
            "decision_id": ("string", "Optional decision identifier to fetch directly."),
            "thread_id": ("string", "Optional thread identifier filter."),
            "status": (
                "string",
                "Optional decision status filter.",
                {"enum": _DECISION_STATE_ENUM},
            ),
            "limit": ("integer", "Maximum decisions to return.", {"default": 50, "minimum": 1, "maximum": 200}),
        },
        (),
        _decisions,
    )


def decision_tool_specs() -> tuple[ToolSpec, ...]:
    return (_request_decision_spec(), _submit_decision_spec(), _decisions_spec())
