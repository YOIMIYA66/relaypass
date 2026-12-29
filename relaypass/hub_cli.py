"""Local Human-in-the-Loop approval CLI, hub inspection, and read-only workbench snapshot builder."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .core import RelayError, utc_now
from .hub_artifacts import write_verified
from .hub_store import APPROVAL_STATES, COLLAB_STATES, DECISION_STATES, HubStore
from .hub_workbench import normalize_workbench_snapshot, render_workbench_html
from .process import file_lock
from .store import JobStore
from .validate import _is_link_or_junction

DEFAULT_LIMIT = 50
DEFAULT_MAX_DIFF_CHARS = 8000


def _require_int(name: str, value: Any, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise RelayError("invalid_args", f"{name} must be an integer >= {minimum}")
    return value


def _linked_exec_state(store: JobStore, job_id: Any) -> str | None:
    if not isinstance(job_id, str) or not job_id:
        return None
    try:
        job = store.load_job(job_id)
    except (RelayError, OSError, ValueError):
        return None
    state = job.get("state")
    return state if isinstance(state, str) else None


def _read_patch_excerpt(store: JobStore, job_id: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    try:
        patch = store.job_dir(job_id) / "changes.patch"
    except RelayError:
        return ""
    if _is_link_or_junction(patch) or _is_link_or_junction(patch.parent):
        return ""
    if not patch.is_file():
        return ""
    try:
        with patch.open("r", encoding="utf-8", errors="replace") as handle:
            return handle.read(max_chars)
    except OSError:
        return ""


def _job_rounds_count(job: dict[str, Any]) -> int:
    rounds = job.get("rounds")
    if isinstance(rounds, list):
        return len(rounds)
    raw = job.get("rounds_count")
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0


def _job_gate_passed(job: dict[str, Any]) -> bool:
    if job.get("state") == "gate_failed":
        return False
    verify = job.get("last_verify")
    return not (isinstance(verify, dict) and verify.get("passed") is False)


def _job_snapshot_entry(store: JobStore, job: dict[str, Any], max_diff_chars: int) -> dict[str, Any]:
    raw_id = job.get("job_id")
    job_id = raw_id if isinstance(raw_id, str) else ""
    return {
        "job_id": job_id,
        "state": job.get("state"),
        "backend": job.get("backend"),
        "rounds_count": _job_rounds_count(job),
        "updated_at": job.get("updated_at"),
        "diff_excerpt": _read_patch_excerpt(store, job_id, max_diff_chars) if job_id else "",
        "gate_passed": _job_gate_passed(job),
        "gate_details": job.get("gate_details") or job.get("error"),
    }


def build_workbench_snapshot(
    store: JobStore,
    hub: HubStore,
    *,
    limit: int = DEFAULT_LIMIT,
    max_diff_chars: int = DEFAULT_MAX_DIFF_CHARS,
) -> dict[str, Any]:
    """Join collaboration hub state with linked job execution evidence and normalize for the workbench."""
    limit = _require_int("limit", limit, 1)
    max_diff_chars = _require_int("max_diff_chars", max_diff_chars, 0)
    summary = hub.summary()
    pending_decisions = hub.list_decisions(status="pending", limit=limit)
    pending_approvals = hub.list_approvals(status="pending", limit=limit)
    raw_threads = hub.list_threads(limit=limit)
    external_reviews = hub.list_external_reviews(limit=limit)

    raw_jobs = store.list_jobs(limit=limit)
    job_by_id: dict[str, dict[str, Any]] = {}
    for job in raw_jobs:
        job_id = job.get("job_id")
        if isinstance(job_id, str) and job_id:
            job_by_id[job_id] = job
    jobs = [_job_snapshot_entry(store, job, max_diff_chars) for job in raw_jobs]

    threads: list[dict[str, Any]] = []
    for thread in raw_threads:
        thread_id = thread.get("thread_id")
        linked_job_id = thread.get("job_id")
        linked = job_by_id.get(linked_job_id) if isinstance(linked_job_id, str) else None
        details = hub.get_thread(thread_id, include_details=True) if isinstance(thread_id, str) else {}
        threads.append(
            {
                **thread,
                "collab_state": thread.get("state"),
                "exec_state": linked.get("state") if linked is not None else _linked_exec_state(store, linked_job_id),
                "messages_count": details.get("messages_count", 0),
            }
        )

    raw = {
        "generated_at": utc_now(),
        "summary": summary,
        "pending_decisions": pending_decisions,
        "pending_approvals": pending_approvals,
        "threads": threads,
        "external_reviews": external_reviews,
        "jobs": jobs,
        "active_reservations": summary.get("active_reservations", 0),
    }
    return normalize_workbench_snapshot(raw)


def add_hub_subparsers(
    sub: Any, add_common_store_args: Callable[[argparse.ArgumentParser], None] | None = None
) -> None:
    """Register local approval commands and the nested `hub` inspection group."""
    def _attach(parser: argparse.ArgumentParser) -> None:
        if add_common_store_args is not None:
            add_common_store_args(parser)

    p_approve = sub.add_parser("approve", help="Approve a pending Hub approval ticket")
    _attach(p_approve)
    p_approve.add_argument("approval_id", help="Approval ticket ID")
    p_approve.add_argument("--by", default="local_user", help="Who is approving (default: local_user)")
    p_approve.add_argument("--note", default="", help="Optional approval note")

    p_reject = sub.add_parser("reject", help="Reject a pending Hub approval ticket")
    _attach(p_reject)
    p_reject.add_argument("approval_id", help="Rejection ticket ID")
    p_reject.add_argument("--by", default="local_user", help="Who is rejecting (default: local_user)")
    p_reject.add_argument("--reason", default="", help="Optional rejection reason")

    p_hub = sub.add_parser("hub", help="Inspect the collaboration hub and build read-only workbench snapshots")
    hub_sub = p_hub.add_subparsers(dest="hub_cmd", required=True)

    p_status = hub_sub.add_parser("status", help="Show collaboration hub summary counts")
    _attach(p_status)

    p_threads = hub_sub.add_parser("threads", help="List collaboration threads with linked execution state")
    _attach(p_threads)
    p_threads.add_argument("--query")
    p_threads.add_argument("--cwd", dest="thread_cwd")
    p_threads.add_argument("--include-archived", action="store_true")
    for action in ("thread-close", "thread-archive", "artifacts", "artifact-get"):
        reader = hub_sub.add_parser(action)
        _attach(reader)
        reader.add_argument("artifact_id" if action == "artifact-get" else "thread_id")
        if action == "thread-close":
            reader.add_argument("--archive", action="store_true", help="Also archive the thread so it hides from default lists")
        if action == "thread-archive":
            reader.add_argument("--unarchive", action="store_true")
        if action == "artifact-get":
            reader.add_argument("--out", type=Path)
        if action == "artifacts":
            reader.add_argument("--limit", type=int, default=100)
            reader.add_argument("--offset", type=int, default=0)
    p_threads.add_argument("--state", choices=tuple(sorted(COLLAB_STATES)), default=None)
    p_threads.add_argument("--job-id", dest="job_id", default=None)
    p_threads.add_argument("--limit", type=int, default=DEFAULT_LIMIT)

    p_prune = hub_sub.add_parser("thread-prune", help="Soft-archive stale threads with no pending tickets or active jobs")
    _attach(p_prune)
    p_prune.add_argument("--older-than-days", type=int, default=7, dest="older_than_days")
    p_prune.add_argument("--cwd", dest="thread_cwd", default=None)
    p_prune.add_argument("--keep-state", action="store_true", default=False, dest="keep_state")
    p_prune.add_argument("--dry-run", action="store_true", default=False, dest="dry_run")

    p_approvals = hub_sub.add_parser("approvals", help="List approval tickets")
    _attach(p_approvals)
    p_approvals.add_argument("--status", choices=tuple(sorted(APPROVAL_STATES)), default=None)
    p_approvals.add_argument("--thread-id", dest="thread_id", default=None)
    p_approvals.add_argument("--job-id", dest="job_id", default=None)
    p_approvals.add_argument("--limit", type=int, default=DEFAULT_LIMIT)

    p_decisions = hub_sub.add_parser("decisions", help="List decision tickets")
    _attach(p_decisions)
    p_decisions.add_argument("--status", choices=tuple(sorted(DECISION_STATES)), default=None)
    p_decisions.add_argument("--thread-id", dest="thread_id", default=None)
    p_decisions.add_argument("--limit", type=int, default=DEFAULT_LIMIT)

    p_decision_cancel = hub_sub.add_parser("decision-cancel", help="Cancel a pending decision ticket")
    _attach(p_decision_cancel)
    p_decision_cancel.add_argument("decision_id", help="Decision ticket ID")
    p_decision_cancel.add_argument("--by", default="local_user", help="Who is cancelling (default: local_user)")
    p_decision_cancel.add_argument("--reason", default="", help="Optional cancellation reason")
    p_decision_cancel.add_argument(
        "--next-state", choices=tuple(sorted(COLLAB_STATES)), default="planning", dest="next_state"
    )

    p_snapshot = hub_sub.add_parser("snapshot", help="Build a normalized JSON or offline HTML workbench snapshot")
    _attach(p_snapshot)
    p_snapshot.add_argument("--format", choices=("json", "html"), default="json")
    p_snapshot.add_argument("--output", type=Path, default=None)
    p_snapshot.add_argument("--raw", action="store_true", default=False)
    p_snapshot.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    p_snapshot.add_argument("--max-diff-chars", dest="max_diff_chars", type=int, default=DEFAULT_MAX_DIFF_CHARS)


def _safe_output_path(raw: Path | str) -> Path:
    absolute = Path(raw).absolute()
    for candidate in (absolute, *absolute.parents):
        if _is_link_or_junction(candidate):
            raise RelayError("invalid_args", f"Refusing to write output through linked path: {candidate}")
    return absolute.resolve()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _snapshot_command(args: argparse.Namespace, store: JobStore, hub: HubStore) -> tuple[int, dict[str, Any] | str]:
    snapshot = build_workbench_snapshot(
        store,
        hub,
        limit=getattr(args, "limit", DEFAULT_LIMIT),
        max_diff_chars=getattr(args, "max_diff_chars", DEFAULT_MAX_DIFF_CHARS),
    )
    fmt = str(getattr(args, "format", "json") or "json").strip().lower()
    if fmt not in ("json", "html"):
        raise RelayError("invalid_args", f"Unsupported snapshot format {fmt!r}")
    output = getattr(args, "output", None)
    if output is not None:
        if fmt == "html":
            content = render_workbench_html(snapshot)
        else:
            content = json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n"
        resolved_out = _safe_output_path(output)
        _atomic_write_text(resolved_out, content)
        return 0, {
            "ok": True,
            "format": fmt,
            "output": str(resolved_out),
            "bytes": len(content.encode("utf-8")),
            "summary": snapshot["summary"],
        }
    if fmt == "html":
        html_text = render_workbench_html(snapshot)
        if bool(getattr(args, "raw", False)):
            return 0, html_text
        return 0, {"ok": True, "format": "html", "html": html_text, "summary": snapshot["summary"]}
    return 0, {"ok": True, **snapshot}


def run_hub_command(args: argparse.Namespace, store: JobStore) -> tuple[int, dict[str, Any] | str]:
    """Execute `approve`, `reject`, or `hub ...` against the shared state dir."""
    hub = HubStore(store.root)
    cmd = getattr(args, "cmd", None) or getattr(args, "command", None)
    if cmd == "approve":
        approval = hub.decide_approval(args.approval_id, approve=True, decided_by=args.by, note=args.note)
        return 0, {"ok": True, "approval": approval}
    if cmd == "reject":
        approval = hub.decide_approval(args.approval_id, approve=False, decided_by=args.by, note=args.reason)
        return 0, {"ok": True, "approval": approval}
    if cmd != "hub":
        raise RelayError("unknown_command", f"Unsupported hub command: {cmd!r}")
    hub_cmd = getattr(args, "hub_cmd", None)
    if hub_cmd == "status":
        return 0, {"ok": True, **hub.summary()}
    if hub_cmd == "thread-close":
        archived = True if getattr(args, "archive", False) else None
        return 0, hub.update_thread(args.thread_id, state="closed", archived=archived)
    if hub_cmd == "thread-archive":
        return 0, hub.update_thread(args.thread_id, archived=not args.unarchive)
    if hub_cmd == "thread-prune":
        with file_lock(store.lock_path):
            active_ids = set(store._read_active_unlocked())
            return 0, hub.prune_threads(
                older_than_days=getattr(args, "older_than_days", 7),
                cwd=getattr(args, "thread_cwd", None),
                close=not getattr(args, "keep_state", False),
                dry_run=bool(getattr(args, "dry_run", False)),
                exclude_job_ids=active_ids,
            )
    if hub_cmd == "artifacts":
        rows = hub.list_artifacts(args.thread_id, limit=args.limit, offset=args.offset)
        return 0, {"artifacts": rows, "count": len(rows)}
    if hub_cmd == "artifact-get":
        if args.out is None:
            return 0, hub.get_artifact(args.artifact_id)
        metadata, data = hub.read_artifact(args.artifact_id)
        write_verified(args.out.expanduser(), data, metadata["sha256"])
        return 0, dict(metadata, sha256_verified=True, written=True)
    if hub_cmd == "threads":
        items = hub.list_threads(
            query=getattr(args, "query", None), cwd=getattr(args, "thread_cwd", None),
            include_archived=getattr(args, "include_archived", False),
            state=getattr(args, "state", None),
            job_id=getattr(args, "job_id", None),
            limit=getattr(args, "limit", DEFAULT_LIMIT),
        )
        enriched = [{**item, "exec_state": _linked_exec_state(store, item.get("job_id"))} for item in items]
        return 0, {"ok": True, "threads": enriched, "count": len(enriched)}
    if hub_cmd == "approvals":
        items = hub.list_approvals(
            status=getattr(args, "status", None),
            thread_id=getattr(args, "thread_id", None),
            job_id=getattr(args, "job_id", None),
            limit=getattr(args, "limit", DEFAULT_LIMIT),
        )
        return 0, {"ok": True, "approvals": items, "count": len(items)}
    if hub_cmd == "decisions":
        items = hub.list_decisions(
            status=getattr(args, "status", None),
            thread_id=getattr(args, "thread_id", None),
            limit=getattr(args, "limit", DEFAULT_LIMIT),
        )
        return 0, {"ok": True, "decisions": items, "count": len(items)}
    if hub_cmd == "decision-cancel":
        cancelled = hub.cancel_decision(
            args.decision_id,
            cancelled_by=getattr(args, "by", "local_user"),
            reason=getattr(args, "reason", ""),
            next_state=getattr(args, "next_state", "planning"),
        )
        return 0, {"ok": True, "decision": cancelled}
    if hub_cmd == "snapshot":
        return _snapshot_command(args, store, hub)
    raise RelayError("unknown_command", f"Unsupported hub subcommand: {hub_cmd!r}")
