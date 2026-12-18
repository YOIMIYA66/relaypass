"""Declarative approval gates for flow steps backed by the local Hub store."""

from __future__ import annotations

from typing import Any

from .core import RelayError
from .events import make_flow_id
from .hub_store import HubStore


class FlowApprovalPaused(RelayError):
    """Raised when a flow step with `require_approval` is waiting for a human decision."""

    def __init__(
        self,
        *,
        approval_id: str,
        step_id: str,
        flow_id: str | None = None,
        message: str | None = None,
    ):
        resolved_flow_id = flow_id or ""
        text = message or f"Flow step {step_id!r} is waiting for approval on ticket {approval_id}"
        super().__init__(
            "flow_waiting_approval",
            text,
            details={
                "approval_id": approval_id,
                "step_id": step_id,
                "flow_id": resolved_flow_id,
                "status": "waiting_approval",
            },
        )
        self.approval_id = approval_id
        self.step_id = step_id
        self.flow_id = resolved_flow_id
        self.status = "waiting_approval"


def check_or_request_step_approval(
    hub: HubStore,
    *,
    flow_id: str,
    step_id: str,
    action: str,
    summary: str,
    existing_approval_id: str | None = None,
    thread_id: str | None = None,
    job_id: str | None = None,
) -> tuple[str, str]:
    """Return `(approval_id, "approved")` or `(approval_id, "pending")`; fail closed on rejections."""
    if existing_approval_id:
        approval = hub.get_approval(existing_approval_id)
        status = str(approval.get("status") or "")
        if status == "approved":
            return existing_approval_id, "approved"
        if status == "pending":
            raise FlowApprovalPaused(approval_id=existing_approval_id, step_id=step_id, flow_id=flow_id)
        raise RelayError(
            "approval_rejected",
            f"Approval {existing_approval_id!r} for flow step {step_id!r} is {status or 'not approved'}",
            details={
                "approval_id": existing_approval_id,
                "step_id": step_id,
                "flow_id": flow_id,
                "status": status,
            },
        )
    created = hub.request_approval(
        action=action,
        summary=summary,
        requested_by=f"flow:{flow_id}",
        thread_id=thread_id,
        job_id=job_id,
        payload={"flow_id": flow_id, "step_id": step_id},
    )
    return str(created["approval_id"]), "pending"


def load_checkpoint_state(previous: dict[str, Any]) -> tuple[dict[str, str], str]:
    raw = previous.get("pending_approvals")
    pending = {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    return pending, str(previous.get("status") or "running")


def checkpoint_fields(status: str, pending: dict[str, str]) -> dict[str, Any]:
    return {"status": status, "pending_approvals": dict(pending)}


def finalize_exit(ctx: Any, exc_type: Any) -> bool:
    with ctx._lock:
        if exc_type is None and ctx._status != "failed":
            ctx._status = "completed"
        return bool(ctx._status in ("waiting_approval", "failed"))


def clear_step_approval(ctx: Any, step_id: str) -> None:
    with ctx._lock:
        if ctx._pending_approvals.pop(step_id, None) is not None:
            ctx._persist_locked()


def is_stage_completed(ctx: Any, stage: str) -> bool:
    return stage in ctx._completed_stages


def _mark_waiting(ctx: Any, step_id: str, approval_id: str, flow_id: str, action: str, summary: str) -> None:
    with ctx._lock:
        ctx._pending_approvals[step_id] = approval_id
        ctx._status = "waiting_approval"
        ctx._persist_locked()
    ctx._emit(
        "approval_required",
        flow_id=flow_id,
        stage=step_id,
        step_id=step_id,
        approval_id=approval_id,
        action=action,
        summary=summary,
    )


def await_step_approval(
    ctx: Any,
    step_id: str,
    *,
    summary: str | None = None,
    action: str = "flow_step",
    thread_id: str | None = None,
    job_id: str | None = None,
) -> None:
    """Pause a flow step on a pending approval ticket or release it once approved."""
    with ctx._lock:
        if ctx.flow_id is None:
            ctx.flow_id = make_flow_id()
        ctx.persist = True
        flow_id = ctx.flow_id or ""
        existing = ctx._pending_approvals.get(step_id)
    effective_summary = summary or f"Flow step {step_id!r} requires approval"
    hub = HubStore(ctx.store.root)
    try:
        approval_id, status = check_or_request_step_approval(
            hub,
            flow_id=flow_id,
            step_id=step_id,
            action=action,
            summary=effective_summary,
            existing_approval_id=existing,
            thread_id=thread_id,
            job_id=job_id,
        )
    except FlowApprovalPaused as paused:
        _mark_waiting(ctx, step_id, paused.approval_id, flow_id, action, effective_summary)
        raise
    except RelayError as exc:
        if exc.code == "approval_rejected":
            rejected_id = str(exc.details.get("approval_id") or "")
            with ctx._lock:
                if rejected_id:
                    ctx._pending_approvals[step_id] = rejected_id
                ctx._status = "failed"
                ctx._persist_locked()
            ctx._emit(
                "approval_rejected",
                flow_id=flow_id,
                stage=step_id,
                step_id=step_id,
                approval_id=rejected_id or None,
                status=exc.details.get("status"),
            )
        raise
    if status == "pending":
        _mark_waiting(ctx, step_id, approval_id, flow_id, action, effective_summary)
        raise FlowApprovalPaused(approval_id=approval_id, step_id=step_id, flow_id=flow_id)
    with ctx._lock:
        ctx._pending_approvals[step_id] = approval_id
        ctx._status = "running"
        ctx._persist_locked()
