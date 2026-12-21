"""Collaboration Hub & External Reviewer MCP tools (v1.9.0 Wave 2)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from .core import RelayError
from .hub_review import (
    apply_external_review_to_job,
    build_decision_context_packet,
    build_external_rework_prompt,
    normalize_external_review,
)
from .hub_store import (
    APPROVAL_STATES,
    COLLAB_STATES,
    DECISION_STATES,
    MESSAGE_KINDS,
    MESSAGE_ROLES,
    HubStore,
)
from .hub_workbench import build_handoff_prompt
from .mcp_hub_artifacts import READ_TOOLS, WRITE_TOOLS, artifact_specs
from .store import JobStore

Property = tuple[Any, ...]
ToolSpec = tuple[str, str, dict[str, Property], tuple[str, ...], Callable[..., dict[str, Any]]]

HUB_READ_ONLY_TOOLS = READ_TOOLS | frozenset({
    "relaypass_thread_list",
    "relaypass_thread_get",
    "relaypass_inbox",
    "relaypass_approvals",
    "relaypass_decisions",
})
HUB_TOOL_NAMES: frozenset[str] = READ_TOOLS | WRITE_TOOLS | frozenset({
    "relaypass_thread_create",
    "relaypass_thread_list",
    "relaypass_thread_get",
    "relaypass_post_message",
    "relaypass_inbox",
    "relaypass_request_decision",
    "relaypass_submit_decision",
    "relaypass_decisions",
    "relaypass_submit_review",
    "relaypass_request_revision",
    "relaypass_approve",
    "relaypass_approvals",
    "relaypass_reserve_files",
})

_VERDICTS = ("PASS", "CHANGES_REQUESTED")
_TERMINAL_JOB_STATES = frozenset({"accepted", "reverted", "cancelled"})
_COLLAB_STATE_ENUM = sorted(COLLAB_STATES)
_MESSAGE_ROLE_ENUM = sorted(MESSAGE_ROLES)
_MESSAGE_KIND_ENUM = sorted(MESSAGE_KINDS)
_APPROVAL_STATE_ENUM = sorted(APPROVAL_STATES)
_DECISION_STATE_ENUM = sorted(DECISION_STATES)
_STRINGS_ARRAY = {"items": {"type": "string"}}


def _arg(args: dict[str, Any], key: str, default: Any = None) -> Any:
    value = args.get(key)
    return default if value is None else value


def _hub(store: JobStore) -> HubStore:
    return HubStore(store.root)


def _thread_create(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return _hub(store).create_thread(
        title=args["title"],
        goal=_arg(args, "goal", ""),
        cwd=args.get("cwd"),
        job_id=args.get("job_id"),
        created_by=_arg(args, "created_by", "coordinator"),
        state=_arg(args, "state", "open"),
        must_preserve=args.get("must_preserve"),
        thread_id=args.get("thread_id"),
    )


def _thread_list(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    threads = _hub(store).list_threads(
        state=args.get("state"),
        job_id=args.get("job_id"),
        cwd=args.get("cwd"), query=args.get("query"),
        include_archived=_arg(args, "include_archived", False),
        limit=_arg(args, "limit", 50),
    )
    return {"threads": threads, "count": len(threads)}


def _thread_get(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    hub = _hub(store)
    include_details = _arg(args, "include_details", True)
    thread = hub.get_thread(
        args["thread_id"],
        include_details=include_details,
    )
    exec_state: Any = None
    job_id = thread.get("job_id")
    if isinstance(job_id, str) and job_id:
        try:
            job = store.load_job(job_id)
        except RelayError as exc:
            if exc.code not in ("job_not_found", "invalid_job_id"):
                raise
        else:
            exec_state = job.get("state")
    thread["exec_state"] = exec_state
    if include_details:
        thread_id = args["thread_id"]
        thread["decisions"] = hub.list_decisions(thread_id=thread_id, limit=20)
        thread["reviews"] = hub.list_external_reviews(thread_id=thread_id, limit=20)
    return thread


def _post_message(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return _hub(store).post_message(
        args["thread_id"],
        sender=args["sender"],
        role=_arg(args, "role", "coordinator"),
        body=args["body"],
        kind=_arg(args, "kind", "message"),
        recipient=args.get("recipient"),
        artifact_refs=args.get("artifact_refs"),
        idempotency_key=args.get("idempotency_key"),
    )


def _inbox(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return _hub(store).list_inbox(
        thread_id=args.get("thread_id"),
        recipient=args.get("recipient"),
        role=args.get("role"),
        cursor=_arg(args, "cursor", 0),
        limit=_arg(args, "limit", 50),
    )


def _request_decision(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    hub = _hub(store)
    thread_id = args["thread_id"]
    thread = hub.get_thread(thread_id, include_details=False)
    resolved_job_id = args.get("job_id") or thread.get("job_id")
    resolved_cwd = args.get("cwd") or thread.get("cwd")
    context_packet = _arg(args, "context_packet", "")
    diff_excerpt = _arg(args, "diff_excerpt", "")
    auto_context = _arg(args, "auto_context", True)
    if auto_context and (not context_packet or not diff_excerpt) and (resolved_job_id or resolved_cwd):
        packet = build_decision_context_packet(
            store,
            job_id=resolved_job_id or None,
            cwd=Path(resolved_cwd) if resolved_cwd else None,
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
    )
    prompt = build_handoff_prompt("decision", decision["decision_id"], thread_id)
    return {**decision, "handoff_prompt": prompt}


def _submit_decision(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return _hub(store).submit_decision(
        args["decision_id"],
        decision=args["decision"],
        decided_by=_arg(args, "decided_by", "architect"),
        rationale=_arg(args, "rationale", ""),
        must_preserve=args.get("must_preserve"),
        next_state=_arg(args, "next_state", "planning"),
    )


def _precheck_review_target(store: JobStore, hub: HubStore, job_id: str, thread_id: str | None) -> dict[str, Any]:
    job = store.load_job(job_id)
    state = job.get("state")
    if state in _TERMINAL_JOB_STATES:
        raise RelayError("job_terminal", f"Cannot record external review for terminal job state {state!r}")
    if state == "running":
        raise RelayError("job_running", "Cannot record external review while job is still running")
    reviews = job.get("external_reviews")
    if reviews is not None and not isinstance(reviews, list):
        raise RelayError("invalid_args", "job external_reviews field is corrupt")
    if thread_id is not None:
        thread = hub.get_thread(thread_id, include_details=False)
        if thread.get("job_id") not in (None, job_id):
            raise RelayError("invalid_args", f"Thread {thread_id!r} belongs to another job")
    return job


def _unsynced_review_id(
    hub: HubStore,
    job: dict[str, Any],
    *,
    job_id: str,
    thread_id: str | None,
    reviewer: str,
    normalized: dict[str, Any],
) -> str | None:
    synced = {
        entry.get("review_id")
        for entry in (job.get("external_reviews") or [])
        if isinstance(entry, dict)
    }
    expected_preserve = list(normalized["must_preserve"])
    if thread_id is not None:
        thread = hub.get_thread(thread_id, include_details=False)
        thread_preserve = thread.get("must_preserve")
        if isinstance(thread_preserve, list):
            expected_preserve = list(dict.fromkeys([*thread_preserve, *expected_preserve]))
    for review in hub.list_external_reviews(job_id=job_id, limit=50):
        if review.get("review_id") in synced:
            continue
        if (
            review.get("thread_id") == thread_id
            and review.get("verdict") == normalized["verdict"]
            and review.get("reviewer") == reviewer
            and review.get("summary") == normalized["summary"]
            and review.get("body") == normalized["body"]
            and review.get("findings") == normalized["findings"]
            and review.get("blocking_findings") == normalized["blocking_findings"]
            and review.get("must_preserve") == expected_preserve
        ):
            return str(review["review_id"])
    return None


def _run_review(store: JobStore, args: dict[str, Any], *, verdict: str) -> dict[str, Any]:
    job_id = store.validate_job_id(args["job_id"])
    with store.hold_job(job_id, op="external review"):
        return _run_review_locked(store, args, verdict=verdict)


def _run_review_locked(store: JobStore, args: dict[str, Any], *, verdict: str) -> dict[str, Any]:
    hub = _hub(store)
    job_id = args["job_id"]
    reviewer = _arg(args, "reviewer", "external")
    thread_id = args.get("thread_id")
    normalized = normalize_external_review(
        verdict=verdict,
        summary=_arg(args, "summary", ""),
        findings=args.get("findings"),
        body=_arg(args, "body", ""),
        must_preserve=args.get("must_preserve"),
    )
    job = _precheck_review_target(store, hub, job_id, thread_id)
    review_id = args.get("review_id")
    if review_id is None:
        review_id = _unsynced_review_id(
            hub, job, job_id=job_id, thread_id=thread_id, reviewer=reviewer, normalized=normalized,
        )
    record = hub.record_external_review(
        job_id=job_id,
        verdict=normalized["verdict"],
        reviewer=reviewer,
        summary=normalized["summary"],
        findings=normalized["findings"],
        blocking_findings=normalized["blocking_findings"],
        thread_id=thread_id,
        must_preserve=normalized["must_preserve"],
        body=normalized["body"],
        review_id=review_id,
    )
    normalized["must_preserve"] = record["must_preserve"]
    applied = apply_external_review_to_job(
        store,
        job_id=job_id,
        review=normalized,
        reviewer=reviewer,
        review_id=record["review_id"],
    )
    rework_prompt = None
    if normalized["verdict"] == "CHANGES_REQUESTED":
        rework_prompt = build_external_rework_prompt(
            blocking_findings=normalized["blocking_findings"] or normalized["findings"],
            summary=normalized["summary"],
            must_preserve=normalized["must_preserve"],
            reviewer=reviewer,
        )
    return {
        "review": record,
        "job_id": job_id,
        "job_state": applied["job_state"],
        "blocking_count": len(normalized["blocking_findings"]),
        "rework_prompt": rework_prompt,
    }


def _submit_review(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return _run_review(store, args, verdict=args["verdict"])


def _request_revision(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    return _run_review(store, args, verdict="CHANGES_REQUESTED")


def _approve(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    hub = _hub(store)
    job_id = args.get("job_id")
    thread_id = args.get("thread_id")
    if not job_id and not thread_id:
        raise RelayError("invalid_args", "relaypass_approve requires job_id or thread_id")
    reviewer = _arg(args, "reviewer", "architect")
    summary = _arg(args, "summary", "Approved")
    must_preserve = args.get("must_preserve")
    review_out = None
    if job_id:
        review_args = {
            "job_id": job_id,
            "summary": summary,
            "reviewer": reviewer,
            "thread_id": thread_id,
            "must_preserve": must_preserve,
        }
        review_out = _run_review(store, review_args, verdict="PASS")
    if _arg(args, "request_local_approval", False):
        approval = hub.request_approval(
            action="approve_job" if job_id else "approve_thread",
            summary=summary,
            requested_by=reviewer,
            thread_id=thread_id,
            job_id=job_id,
        )
        return {
            "status": "waiting_approval",
            "approval": approval,
            "handoff_prompt": build_handoff_prompt("approval", approval["approval_id"], thread_id),
            "review": review_out,
        }
    if thread_id:
        updated_thread = hub.update_thread_state(
            thread_id, "approved", job_id=job_id, must_preserve=must_preserve
        )
        return {"status": "approved", "thread": updated_thread, "review": review_out}
    return {"status": "approved", "review": review_out}


def _approvals(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    hub = _hub(store)
    approval_id = args.get("approval_id")
    if approval_id:
        return {"approval": hub.get_approval(approval_id)}
    items = hub.list_approvals(
        thread_id=args.get("thread_id"),
        job_id=args.get("job_id"),
        status=args.get("status"),
        limit=_arg(args, "limit", 50),
    )
    return {"approvals": items, "count": len(items)}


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


def _reserve_files(store: JobStore, args: dict[str, Any]) -> dict[str, Any]:
    hub = _hub(store)
    release_id = args.get("release_reservation_id")
    if release_id:
        return hub.release_reservation(release_id)
    thread_id = args.get("thread_id")
    agent = args.get("agent")
    paths = args.get("paths")
    if not thread_id or not agent or not paths:
        raise RelayError(
            "invalid_args",
            "relaypass_reserve_files requires thread_id, agent, and paths unless releasing a reservation",
        )
    return hub.reserve_files(
        thread_id,
        agent=agent,
        paths=paths,
        reason=_arg(args, "reason", ""),
        ttl_seconds=_arg(args, "ttl_seconds", 1800),
    )


def _thread_tool_specs() -> tuple[ToolSpec, ...]:
    return (
        (
            "relaypass_thread_create",
            "Create a collaboration thread tracking goal, linked job, and must-preserve invariants.",
            {
                "title": ("string", "Thread title."),
                "goal": ("string", "Collaboration goal for the thread.", {"default": ""}),
                "cwd": ("string", "Optional working directory associated with the thread."),
                "job_id": ("string", "Optional JobStore job identifier linked to the thread."),
                "created_by": ("string", "Actor creating the thread.", {"default": "coordinator"}),
                "state": ("string", "Initial collaboration state.", {"enum": _COLLAB_STATE_ENUM, "default": "open"}),
                "must_preserve": ("array", "Invariants that must survive rework.", _STRINGS_ARRAY),
                "thread_id": ("string", "Optional caller-supplied thread identifier."),
            },
            ("title",),
            _thread_create,
        ),
        (
            "relaypass_thread_list",
            "List collaboration threads filtered by state, linked job, or working directory.",
            {
                "state": ("string", "Optional collaboration state filter.", {"enum": _COLLAB_STATE_ENUM}),
                "job_id": ("string", "Optional linked job identifier filter."),
                "cwd": ("string", "Optional working directory filter."),
                "query": ("string", "Literal substring of title, goal, ID, path or messages."),
                "include_archived": ("boolean", "Include hidden threads.", {"default": False}),
                "limit": (
                    "integer",
                    "Maximum threads to return.",
                    {"default": 50, "minimum": 1, "maximum": 200},
                ),
            },
            (),
            _thread_list,
        ),
        (
            "relaypass_thread_get",
            "Get one collaboration thread with linked execution state and decision/review details.",
            {
                "thread_id": ("string", "Identifier of the thread to inspect."),
                "include_details": (
                    "boolean",
                    "Include message/ticket counts plus decision and review details.",
                    {"default": True},
                ),
            },
            ("thread_id",),
            _thread_get,
        ),
        (
            "relaypass_post_message",
            "Append an idempotent message to a collaboration thread mailbox.",
            {
                "thread_id": ("string", "Destination thread identifier."),
                "sender": ("string", "Sender identity."),
                "role": ("string", "Sender role.", {"enum": _MESSAGE_ROLE_ENUM, "default": "coordinator"}),
                "body": ("string", "Message body text."),
                "kind": ("string", "Message kind.", {"enum": _MESSAGE_KIND_ENUM, "default": "message"}),
                "recipient": ("string", "Optional recipient identity filter target."),
                "artifact_refs": ("array", "Optional artifact reference identifiers.", _STRINGS_ARRAY),
                "idempotency_key": ("string", "Optional key deduplicating identical retried posts."),
            },
            ("thread_id", "sender", "body"),
            _post_message,
        ),
        (
            "relaypass_inbox",
            "Read thread or global mailbox messages with cursor pagination.",
            {
                "thread_id": ("string", "Optional thread identifier to scope the inbox."),
                "recipient": ("string", "Optional recipient identity filter."),
                "role": ("string", "Optional sender role filter.", {"enum": _MESSAGE_ROLE_ENUM}),
                "cursor": ("integer", "Last seen sequence/id; returns newer messages.", {"default": 0, "minimum": 0}),
                "limit": ("integer", "Maximum messages to return.", {"default": 50, "minimum": 1, "maximum": 200}),
            },
            (),
            _inbox,
        ),
    )


def _decision_tool_specs() -> tuple[ToolSpec, ...]:
    return (
        (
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
            },
            ("thread_id", "question"),
            _request_decision,
        ),
        (
            "relaypass_submit_decision",
            "Resolve a pending decision and propagate must-preserve invariants to the thread.",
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
            },
            ("decision_id", "decision"),
            _submit_decision,
        ),
        (
            "relaypass_decisions",
            "Inspect one decision ticket or list decision tickets filtered by thread or status.",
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
        ),
    )


def _review_tool_specs() -> tuple[ToolSpec, ...]:
    review_fields: dict[str, Property] = {
        "reviewer": ("string", "Reviewer identity.", {"default": "external"}),
        "summary": ("string", "Optional review summary.", {"default": ""}),
        "findings": ("array", "Optional explicit findings list.", _STRINGS_ARRAY),
        "body": ("string", "Optional review body text.", {"default": ""}),
        "thread_id": ("string", "Optional thread identifier to update and link."),
        "must_preserve": ("array", "Invariants that must survive rework.", _STRINGS_ARRAY),
        "review_id": ("string", "Optional caller-supplied review identifier."),
    }
    return (
        (
            "relaypass_submit_review",
            "Submit a validated external review and apply it to the linked job with fail-closed guards.",
            {
                "job_id": ("string", "Job identifier under external review."),
                "verdict": (
                    "string",
                    "Review verdict.",
                    {"enum": list(_VERDICTS)},
                ),
                **review_fields,
            },
            ("job_id", "verdict"),
            _submit_review,
        ),
        (
            "relaypass_request_revision",
            "Request changes on a job and return a blocking-only rework prompt.",
            {
                "job_id": ("string", "Job identifier needing revision."),
                **review_fields,
            },
            ("job_id",),
            _request_revision,
        ),
        (
            "relaypass_approve",
            "Approve a job or thread, optionally creating a local pending approval ticket.",
            {
                "job_id": ("string", "Optional job identifier to approve via PASS review."),
                "thread_id": ("string", "Optional thread identifier to transition to approved."),
                "reviewer": ("string", "Approver identity.", {"default": "architect"}),
                "summary": ("string", "Approval summary.", {"default": "Approved"}),
                "must_preserve": ("array", "Invariants that must survive rework.", _STRINGS_ARRAY),
                "request_local_approval": (
                    "boolean",
                    "Create a pending local approval ticket instead of approving immediately.",
                    {"default": False},
                ),
            },
            (),
            _approve,
        ),
        (
            "relaypass_approvals",
            "Inspect one approval ticket or list approval tickets filtered by status, thread, or job.",
            {
                "approval_id": ("string", "Optional approval identifier to fetch directly."),
                "thread_id": ("string", "Optional thread identifier filter."),
                "job_id": ("string", "Optional job identifier filter."),
                "status": ("string", "Optional approval status filter.", {"enum": _APPROVAL_STATE_ENUM}),
                "limit": ("integer", "Maximum approvals to return.", {"default": 50, "minimum": 1, "maximum": 200}),
            },
            (),
            _approvals,
        ),
    )


def _reservation_tool_specs() -> tuple[ToolSpec, ...]:
    return (
        (
            "relaypass_reserve_files",
            "Advisory file reservation for concurrent agents, with conflict detection and release.",
            {
                "thread_id": ("string", "Thread identifier owning the reservation."),
                "agent": ("string", "Agent identity claiming the paths."),
                "paths": ("array", "Repository-relative paths to reserve.", _STRINGS_ARRAY),
                "reason": ("string", "Optional reservation reason.", {"default": ""}),
                "ttl_seconds": (
                    "integer",
                    "Reservation lifetime in seconds.",
                    {"default": 1800, "minimum": 1, "maximum": 86400},
                ),
                "release_reservation_id": ("string", "Reservation identifier to release instead of reserving."),
            },
            (),
            _reserve_files,
        ),
    )


def build_hub_tool_specs() -> tuple[ToolSpec, ...]:
    """Return `(name, description, properties, required, handler)` tuples for Collaboration Hub MCP tools."""
    return (
        _thread_tool_specs()
        + _decision_tool_specs()
        + _review_tool_specs()
        + _reservation_tool_specs()
        + artifact_specs()
    )
