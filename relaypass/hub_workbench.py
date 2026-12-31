"""Early read-only local workbench prototype rendering self-contained HTML snapshots."""

from __future__ import annotations

import html
import json
from typing import Any

from .core import utc_now

SNAPSHOT_SCHEMA_VERSION = "1.9-readonly-v1"

_COLLAB_OK = frozenset({"approved", "completed", "done", "merged", "resolved", "closed"})
_COLLAB_WARN = frozenset({"waiting_decision", "waiting_approval", "waiting_review", "waiting", "pending", "in_review", "needs_decision"})
_COLLAB_DANGER = frozenset({"needs_revision", "changes_requested", "rejected", "blocked", "failed", "aborted", "cancelled"})
_COLLAB_INFO = frozenset({"running", "active", "in_progress", "working", "executing"})
_EXEC_OK = frozenset({"completed", "passed", "success", "succeeded", "done"})
_EXEC_INFO = frozenset({"running", "queued", "pending", "starting", "in_progress", "created"})
_EXEC_DANGER = frozenset({"failed", "error", "errored", "aborted", "cancelled", "canceled", "gate_failed", "verify_failed", "blocked", "timeout"})
_VERDICT_OK = frozenset({"pass", "passed", "approved", "ok"})
_VERDICT_DANGER = frozenset({"changes_requested", "fail", "failed", "blocked", "rejected"})
_VERDICT_WARN = frozenset({"pending", "reviewing", "running"})
_COLLAB_TONES = {
    **dict.fromkeys(_COLLAB_OK, "ok"), **dict.fromkeys(_COLLAB_DANGER, "danger"),
    **dict.fromkeys(_COLLAB_WARN, "warn"), **dict.fromkeys(_COLLAB_INFO, "info"),
}
_EXEC_TONES = {**dict.fromkeys(_EXEC_OK, "ok"), **dict.fromkeys(_EXEC_DANGER, "danger"), **dict.fromkeys(_EXEC_INFO, "info")}
_VERDICT_TONES = {**dict.fromkeys(_VERDICT_OK, "ok"), **dict.fromkeys(_VERDICT_DANGER, "danger"), **dict.fromkeys(_VERDICT_WARN, "warn")}
_KPI_DEFS = (
    ("Pending Decisions", "pending_decisions"), ("Pending Approvals", "pending_approvals"),
    ("Active Threads", "threads_total"), ("External Reviews", "external_reviews"), ("Jobs", "jobs_total"),
)
_TABS = ("all", "inbox", "threads", "reviews")
_TAB_LABELS = {"all": "All", "inbox": "Inbox", "threads": "Threads", "reviews": "Reviews"}


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)
    except (TypeError, ValueError):
        return str(value)


def _int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "pass", "passed"}
    if isinstance(value, (bool, int, float)):
        return bool(value)
    return False


def _record(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _string_list(value: Any) -> list[str]:
    return [text for item in _items(value) if (text := _text(item))]


def _normalize_decision(raw: Any) -> dict[str, Any]:
    item = _record(raw)
    target = _text(item.get("review_target")).strip()
    scopes = _string_list(item.get("scope_paths"))
    return {
        "decision_id": _text(item.get("decision_id")) or _text(item.get("id")),
        "thread_id": _text(item.get("thread_id")), "job_id": _text(item.get("job_id")),
        "status": _text(item.get("status")).strip().lower() or "pending",
        "question": _text(item.get("question")), "options": _string_list(item.get("options")),
        "context_packet": _text(item.get("context_packet")), "diff_excerpt": _text(item.get("diff_excerpt")),
        "requested_by": _text(item.get("requested_by")), "created_at": _text(item.get("created_at")),
        **({"review_target": target} if target else {}),
        **({"scope_paths": scopes} if scopes else {}),
    }


def _normalize_approval(raw: Any) -> dict[str, Any]:
    item = _record(raw)
    return {
        "approval_id": _text(item.get("approval_id")) or _text(item.get("id")),
        "thread_id": _text(item.get("thread_id")), "job_id": _text(item.get("job_id")),
        "action": _text(item.get("action")), "status": _text(item.get("status")).strip().lower() or "pending",
        "summary": _text(item.get("summary")), "requested_by": _text(item.get("requested_by")),
        "created_at": _text(item.get("created_at")),
    }


def _normalize_thread(raw: Any) -> dict[str, Any]:
    item = _record(raw)
    return {
        "thread_id": _text(item.get("thread_id")), "title": _text(item.get("title")),
        "goal": _text(item.get("goal")), "cwd": _text(item.get("cwd")),
        "collab_state": _text(item.get("collab_state")).strip().lower() or "unknown",
        "job_id": _text(item.get("job_id")), "exec_state": _text(item.get("exec_state")).strip().lower() or "unknown",
        "must_preserve": _string_list(item.get("must_preserve")), "messages_count": _int(item.get("messages_count")),
        "updated_at": _text(item.get("updated_at")),
    }


def _normalize_review(raw: Any) -> dict[str, Any]:
    item = _record(raw)
    return {
        "review_id": _text(item.get("review_id")), "thread_id": _text(item.get("thread_id")),
        "job_id": _text(item.get("job_id")), "verdict": _text(item.get("verdict")).strip().upper(),
        "reviewer": _text(item.get("reviewer")), "summary": _text(item.get("summary")),
        "blocking_findings": _string_list(item.get("blocking_findings")), "findings": _string_list(item.get("findings")),
        "created_at": _text(item.get("created_at")),
    }


def _normalize_job(raw: Any) -> dict[str, Any]:
    item = _record(raw)
    return {
        "job_id": _text(item.get("job_id")), "state": _text(item.get("state")).strip().lower() or "unknown",
        "backend": _text(item.get("backend")), "rounds_count": _int(item.get("rounds_count")),
        "updated_at": _text(item.get("updated_at")), "diff_excerpt": _text(item.get("diff_excerpt")),
        "gate_passed": _bool(item.get("gate_passed")), "gate_details": _text(item.get("gate_details")),
    }


def normalize_workbench_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    source = raw if isinstance(raw, dict) else {}
    decisions = [_normalize_decision(entry) for entry in _items(source.get("pending_decisions")) if isinstance(entry, dict)]
    approvals = [_normalize_approval(entry) for entry in _items(source.get("pending_approvals")) if isinstance(entry, dict)]
    threads = [_normalize_thread(entry) for entry in _items(source.get("threads")) if isinstance(entry, dict)]
    reviews = [_normalize_review(entry) for entry in _items(source.get("external_reviews")) if isinstance(entry, dict)]
    jobs = [_normalize_job(entry) for entry in _items(source.get("jobs")) if isinstance(entry, dict)]
    job_states = {job["job_id"]: job["state"] for job in jobs if job["job_id"]}
    for thread in threads:
        if thread["exec_state"] == "unknown" and thread["job_id"] in job_states:
            thread["exec_state"] = job_states[thread["job_id"]]
    reservations_raw = source.get("active_reservations")
    reservations = len(_items(reservations_raw)) if isinstance(reservations_raw, list) else _int(reservations_raw)
    computed: dict[str, int] = {
        "threads_total": len(threads), "pending_decisions": len(decisions),
        "pending_approvals": len(approvals), "external_reviews": len(reviews),
        "active_reservations": reservations, "jobs_total": len(jobs),
    }
    raw_summary = _record(source.get("summary"))
    summary = {
        key: default if raw_summary.get(key) is None else _int(raw_summary.get(key), default)
        for key, default in computed.items()
    }
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "generated_at": _text(source.get("generated_at")) or utc_now(),
        "summary": summary, "pending_decisions": decisions, "pending_approvals": approvals,
        "threads": threads, "external_reviews": reviews, "jobs": jobs,
    }


def build_handoff_prompt(ticket_kind: str, ticket_id: str, thread_id: str | None = None) -> str:
    kind = " ".join(_text(ticket_kind).strip().lower().split()) or "ticket"
    ident = " ".join(_text(ticket_id).split())
    thread = " ".join(_text(thread_id).split()) if thread_id is not None else ""
    thread_note = f" (thread {thread})" if thread else ""
    if kind in {"decision", "decisions"}:
        return f"Process pending relaypass decision {ident}{thread_note} via MCP."
    if kind in {"approval", "approvals"}:
        return f"Review pending relaypass approval {ident}{thread_note} locally: relaypass approve {ident}"
    return f"Inspect pending relaypass {kind} {ident}{thread_note} locally."


def _plain(value: Any) -> str:
    return " ".join(_text(value).replace("`", "").split())


def build_decision_review_prompt(
    decision_id: str,
    thread_id: str | None = None,
    *,
    cwd: str | None = None,
    expected_head: str | None = None,
    authorize_writeback: bool = True,
    review_target: str | None = None,
    scope_paths: list[str] | None = None,
) -> str:
    ident = _plain(decision_id)
    thread = _plain(thread_id) if thread_id is not None else ""
    repo = _plain(cwd) if cwd is not None else ""
    head = _plain(expected_head) if expected_head is not None else ""
    target = _plain(review_target) if review_target is not None else ""
    scopes = [p for p in map(_plain, scope_paths or ()) if p]
    scope_text = ", ".join(scopes[:5]) + (f" (+{len(scopes) - 5} more)" if len(scopes) > 5 else "")
    details = [p for p in (f"thread {thread}" if thread else "",
        f"cwd {repo}" if repo else "",
        f"review_target {target}" if target else "",
        f"scope_paths {scope_text}" if scopes else "",
        f"expected_head {head}" if head else "") if p]
    meta = f" ({', '.join(details)})" if details else ""
    if not authorize_writeback:
        return (
            f"Review pending relaypass decision {ident}{meta} via MCP "
            "(read-only; do not write back, modify repo code, or grant execution approval)."
        )
    if target or scopes:
        scoped = [f"review_target={target}" if target else "", "scope_paths" if scopes else "", f"expected_head={head}" if head else ""]
        git_args = ", ".join(p for p in scoped if p)
    else:
        git_args = f"expected_head={head}" if head else "expected_head"
    return (
        f"Review pending relaypass decision {ident}{meta} via MCP. "
        "Writeback authorized: submit one atomic relaypass_submit_decision call "
        f"(with message_body, idempotency_key, and {git_args}) and verify writeback_verified=true. "
        "Do not modify repo code or grant execution approval."
    )


def _esc(value: Any) -> str:
    return html.escape(_text(value), quote=True)


def _tone(kind: str, value: str) -> str:
    table = {"collab": _COLLAB_TONES, "exec": _EXEC_TONES, "verdict": _VERDICT_TONES}.get(kind, {})
    return table.get(value.strip().lower(), "neutral")


def _pill(kind: str, value: str) -> str:
    label = _esc(value or "unknown")
    tone = _tone(kind, value or "unknown")
    if kind == "verdict":
        return f'<span class="verdict-pill {tone}">{label}</span>'
    title = "Collaboration State" if kind == "collab" else "Execution State"
    prefix = "Collab" if kind == "collab" else "Exec"
    return (
        f'<span class="pill pill-{kind} {tone}" title="{title}">'
        f'<span class="pill-kind">{prefix}</span>{label}</span>'
    )


def _copy_button(text: str, label: str = "Copy") -> str:
    label_attr = f' data-label="{_esc(label)}"' if label != "Copy" else ""
    return f'<button type="button" class="copy-btn" data-copy="{_esc(text)}"{label_attr}>{_esc(label)}</button>'


def _meta_bits(pairs: list[tuple[str, str]]) -> str:
    bits = [
        f"<span>{_esc(label)} <code>{_esc(value)}</code></span>" if label else f"<span>{_esc(value)}</span>"
        for label, value in pairs if value
    ]
    return f'<div class="meta">{"".join(bits)}</div>' if bits else ""


def _fold(summary: str, body: Any) -> str:
    return f'<details class="fold"><summary>{_esc(summary)}</summary><pre>{_esc(body)}</pre></details>'


def _render_kpis(snapshot: dict[str, Any]) -> str:
    summary = _record(snapshot.get("summary"))
    cells = [
        f'<div class="kpi"><span class="kpi-value">{_int(summary.get(key))}</span>'
        f'<span class="kpi-label">{_esc(label)}</span></div>'
        for label, key in _KPI_DEFS
    ]
    return '<section class="kpis" aria-label="Overview">' + "".join(cells) + "</section>"


def _render_decision_card(
    item: dict[str, Any], *, cwd: str | None = None, expected_head: str | None = None
) -> str:
    decision_id = _text(item.get("decision_id"))
    thread_id = _text(item.get("thread_id"))
    prompt = build_handoff_prompt("decision", decision_id, thread_id or None)
    writeback_prompt = build_decision_review_prompt(
        decision_id, thread_id or None, cwd=cwd, expected_head=expected_head, authorize_writeback=True,
        review_target=_text(item.get("review_target")) or None, scope_paths=_string_list(item.get("scope_paths")) or None)
    meta = _meta_bits([
        ("thread", thread_id), ("target", _text(item.get("review_target"))), ("job", _text(item.get("job_id"))),
        ("by", _text(item.get("requested_by"))), ("", _text(item.get("created_at"))),
    ])
    options = _string_list(item.get("options"))
    options_html = '<ul class="options">' + "".join(f"<li>{_esc(o)}</li>" for o in options) + "</ul>" if options else ""
    context_html = _fold("Context packet", item.get("context_packet")) if _text(item.get("context_packet")) else ""
    diff_html = _fold("Diff excerpt", item.get("diff_excerpt")) if _text(item.get("diff_excerpt")) else ""
    return (
        '<article class="card" data-card data-kind="decision" tabindex="0">'
        '<div class="card-head">'
        f'<div><span class="ticket-kind">Decision</span> <code class="ticket-id">{_esc(decision_id)}</code></div>'
        f'{_pill("collab", _text(item.get("status")))}</div>'
        f'<h3 class="question">{_esc(item.get("question"))}</h3>'
        f'{meta}{options_html}{context_html}{diff_html}'
        f'<div class="copy-row"><code class="prompt">{_esc(prompt)}</code>'
        f'<span class="copy-actions">{_copy_button(prompt)}{_copy_button(writeback_prompt, "Copy writeback")}</span></div>'
        "</article>"
    )


def _render_approval_card(item: dict[str, Any]) -> str:
    approval_id = _text(item.get("approval_id"))
    approve_cmd = f"relaypass approve {approval_id}"
    reject_cmd = f"relaypass reject {approval_id}"
    meta = _meta_bits([
        ("thread", _text(item.get("thread_id"))), ("job", _text(item.get("job_id"))),
        ("by", _text(item.get("requested_by"))), ("", _text(item.get("created_at"))),
    ])
    summary_html = f'<p class="summary">{_esc(item.get("summary"))}</p>' if _text(item.get("summary")) else ""
    return (
        '<article class="card" data-card data-kind="approval" tabindex="0">'
        '<div class="card-head">'
        f'<div><span class="ticket-kind">Approval</span> <code class="ticket-id">{_esc(approval_id)}</code></div>'
        f'{_pill("collab", _text(item.get("status")))}</div>'
        f'<h3 class="question">{_esc(item.get("action"))}</h3>'
        f'{summary_html}{meta}'
        f'<div class="cli-row"><code>{_esc(approve_cmd)}</code>{_copy_button(approve_cmd)}</div>'
        f'<div class="cli-row"><code>{_esc(reject_cmd)}</code>{_copy_button(reject_cmd)}</div>'
        "</article>"
    )


def _render_inbox(snapshot: dict[str, Any]) -> str:
    decisions = _items(snapshot.get("pending_decisions"))
    approvals = _items(snapshot.get("pending_approvals"))
    parts = [
        '<section class="panel" id="inbox" data-section="inbox">',
        '<div class="panel-head"><h2>Priority Inbox</h2>'
        '<span class="panel-sub">WAITING_DECISION &amp; WAITING_APPROVAL</span></div>',
    ]
    if decisions:
        thread_cwd = {
            tid: cwd
            for thread in _items(snapshot.get("threads"))
            if (tid := _text(thread.get("thread_id"))) and (cwd := _text(thread.get("cwd")))
        }
        parts.append(f'<h3 class="group-title">Pending Decisions <span class="count">{len(decisions)}</span></h3>')
        parts.extend(_render_decision_card(item, cwd=thread_cwd.get(_text(item.get("thread_id")))) for item in decisions)
    if approvals:
        parts.append(f'<h3 class="group-title">Pending Approvals <span class="count">{len(approvals)}</span></h3>')
        parts.extend(_render_approval_card(item) for item in approvals)
    if not decisions and not approvals:
        parts.append('<div class="empty" data-empty="inbox">Inbox is clear — no pending decisions or approvals.</div>')
    parts.append("</section>")
    return "\n".join(parts)


def _render_threads(snapshot: dict[str, Any]) -> str:
    threads = _items(snapshot.get("threads"))
    parts = [
        '<section class="panel" id="threads" data-section="threads">',
        '<div class="panel-head"><h2>Threads &amp; Dual-State</h2>'
        '<span class="panel-sub">Collaboration State vs Execution State</span></div>',
    ]
    if not threads:
        parts.append('<div class="empty" data-empty="threads">No collaboration threads recorded in this snapshot.</div>')
        parts.append("</section>")
        return "\n".join(parts)
    rows = []
    for thread in threads:
        title_html = _esc(thread.get("title")) or '<span class="muted">Untitled thread</span>'
        identity = f'<div class="thread-title">{title_html}</div>'
        identity += f'<div class="thread-id"><code>{_esc(thread.get("thread_id"))}</code>'
        if _int(thread.get("messages_count")):
            identity += f' <span class="muted">· {_int(thread.get("messages_count"))} msgs</span>'
        identity += "</div>"
        if _text(thread.get("goal")):
            identity += f'<div class="goal">{_esc(thread.get("goal"))}</div>'
        if _text(thread.get("cwd")):
            identity += f'<div class="cwd"><code>{_esc(thread.get("cwd"))}</code></div>'
        job_id = _text(thread.get("job_id"))
        job_html = f"<code>{_esc(job_id)}</code>" if job_id else '<span class="muted">—</span>'
        invariants = _string_list(thread.get("must_preserve"))
        chips = "".join(f'<span class="chip">{_esc(inv)}</span>' for inv in invariants)
        preserve_html = f'<div class="chips">{chips}</div>' if invariants else '<span class="muted">—</span>'
        updated = _text(thread.get("updated_at"))
        updated_html = f'<span class="time">{_esc(updated)}</span>' if updated else '<span class="muted">—</span>'
        rows.append(
            f'<tr data-card tabindex="0"><td>{identity}</td>'
            f'<td>{_pill("collab", _text(thread.get("collab_state")))}</td><td>{job_html}</td>'
            f'<td>{_pill("exec", _text(thread.get("exec_state")))}</td>'
            f'<td>{preserve_html}</td><td>{updated_html}</td></tr>'
        )
    parts.append(
        '<div class="table-wrap"><table class="threads"><thead><tr>'
        "<th>Thread</th><th>Collab State</th><th>Linked Job</th><th>Exec State</th>"
        "<th>Must Preserve</th><th>Updated</th></tr></thead>"
        f'<tbody>{"".join(rows)}</tbody></table></div>'
    )
    parts.append("</section>")
    return "\n".join(parts)


def _render_job_evidence(job: dict[str, Any]) -> str:
    gate_html = '<span class="verdict-pill ok">Gate PASS</span>' if job.get("gate_passed") else '<span class="verdict-pill danger">Gate FAIL</span>'
    meta = _meta_bits([
        ("backend", _text(job.get("backend"))), ("", f'{_int(job.get("rounds_count"))} rounds'),
        ("", _text(job.get("updated_at"))),
    ])
    diff = _text(job.get("diff_excerpt"))
    details = _text(job.get("gate_details"))
    folds = ""
    if diff:
        folds += _fold("Diff excerpt", diff)
    if details:
        folds += _fold("Gate details", details)
    if not folds:
        folds = '<p class="muted">No diff excerpt or gate details recorded.</p>'
    return (
        '<div class="evidence"><div class="evidence-head">'
        f'<code>{_esc(job.get("job_id"))}</code> {_pill("exec", _text(job.get("state")))} {gate_html}</div>'
        f'{meta}{folds}</div>'
    )


def _finding_block(title: str, entries: list[str], extra_class: str = "") -> str:
    listing = "".join(f"<li>{_esc(entry)}</li>" for entry in entries)
    body = f"<ul>{listing}</ul>" if entries else '<p class="muted">None recorded.</p>'
    css = f"findings {extra_class}".strip()
    return (
        f'<div class="{css}"><div class="findings-title">{_esc(title)} '
        f'<span class="count">{len(entries)}</span></div>{body}</div>'
    )


def _render_review_card(review: dict[str, Any], job: dict[str, Any] | None) -> str:
    verdict = _text(review.get("verdict")) or "PENDING"
    blocking = _string_list(review.get("blocking_findings"))
    blocked = set(blocking)
    advisory = [item for item in _string_list(review.get("findings")) if item not in blocked]
    meta = _meta_bits([
        ("thread", _text(review.get("thread_id"))), ("job", _text(review.get("job_id"))),
        ("reviewer", _text(review.get("reviewer"))), ("", _text(review.get("created_at"))),
    ])
    summary_html = f'<p class="summary">{_esc(review.get("summary"))}</p>' if _text(review.get("summary")) else ""
    if job is not None:
        evidence_html = (
            '<div class="linked-evidence"><div class="subhead">Linked job evidence</div>'
            f"{_render_job_evidence(job)}</div>"
        )
    elif _text(review.get("job_id")):
        evidence_html = (
            '<div class="linked-evidence"><p class="muted">Linked job '
            f'<code>{_esc(review.get("job_id"))}</code> is not present in this snapshot.</p></div>'
        )
    else:
        evidence_html = ""
    return (
        '<article class="card review" data-card data-kind="review" tabindex="0">'
        '<div class="card-head">'
        f'<div><span class="ticket-kind">Review</span> <code class="ticket-id">{_esc(review.get("review_id"))}</code></div>'
        f'{_pill("verdict", verdict)}</div>'
        f'{meta}{summary_html}'
        f'{_finding_block("Blocking findings", blocking, "blocking")}'
        f'{_finding_block("Advisory findings", advisory)}{evidence_html}</article>'
    )


def _render_reviews(snapshot: dict[str, Any]) -> str:
    reviews = _items(snapshot.get("external_reviews"))
    jobs = _items(snapshot.get("jobs"))
    jobs_by_id = {_text(job.get("job_id")): job for job in jobs if _text(job.get("job_id"))}
    parts = [
        '<section class="panel" id="reviews" data-section="reviews">',
        '<div class="panel-head"><h2>External Reviews &amp; Gate Evidence</h2>'
        '<span class="panel-sub">Verdicts, findings, and mechanical gates</span></div>',
    ]
    shown_jobs: set[str] = set()
    if reviews:
        for review in reviews:
            job_id = _text(review.get("job_id"))
            job = jobs_by_id.get(job_id) if job_id else None
            if job is not None:
                shown_jobs.add(job_id)
            parts.append(_render_review_card(review, job))
    else:
        parts.append('<div class="empty" data-empty="reviews">No external reviews recorded in this snapshot.</div>')
    extra_jobs = [job for job in jobs if _text(job.get("job_id")) not in shown_jobs]
    if extra_jobs:
        parts.append(
            f'<h3 class="group-title">Job Gate Evidence <span class="count">{len(extra_jobs)}</span></h3>'
        )
        parts.extend(_render_job_evidence(job) for job in extra_jobs)
    parts.append("</section>")
    return "\n".join(parts)


def _render_tabs() -> str:
    buttons = []
    for key in _TABS:
        active = key == "all"
        css = "tab is-active" if active else "tab"
        pressed = "true" if active else "false"
        buttons.append(
            f'<button type="button" class="{css}" data-filter="{key}" '
            f'aria-pressed="{pressed}">{_TAB_LABELS[key]}</button>'
        )
    return '<nav class="tabs" aria-label="Filter sections">' + "".join(buttons) + "</nav>"


_HEADER = (
    '<header class="topbar"><div class="brand"><span class="dot" aria-hidden="true"></span>'
    '<span>relaypass <span class="muted">/ workbench</span></span></div><div class="toolbar">'
    '<input id="search" class="search" type="search" placeholder="Filter cards… ( / )" aria-label="Filter cards">'
    '<button type="button" id="theme-toggle" class="ghost-btn" aria-label="Toggle color theme">Theme</button></div></header>'
)
_BANNER = (
    '<div class="banner" role="status"><strong>Read-only snapshot</strong> · '
    "Internal v1.9.0 workbench prototype — mutations stay in the CLI / MCP.</div>"
)
_CSS = """
:root{color-scheme:light;--bg:#f4f6fa;--surface:#fff;--surface-2:#eef2f8;--border:#d8e0ec;--text:#1a2433;--muted:#5d6b80;--accent:#2557d6;--accent-soft:#e6edff;--ok:#17784a;--ok-bg:#e3f6ec;--warn:#8a5a00;--warn-bg:#fff3d6;--danger:#b42318;--danger-bg:#fde7e5;--info:#155e9c;--info-bg:#e3f2fd;--neutral:#4b5563;--neutral-bg:#eef0f4;--radius:12px;--shadow:0 1px 2px rgba(16,24,40,.06),0 8px 24px rgba(16,24,40,.05);--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#0c111b;--surface:#131b29;--surface-2:#1a2435;--border:#2a3750;--text:#e6edf7;--muted:#9aa8bd;--accent:#7aa2ff;--accent-soft:#1e2c4d;--ok:#6ee7a8;--ok-bg:#123326;--warn:#f5c451;--warn-bg:#3a2b0c;--danger:#ff8f85;--danger-bg:#3d1715;--info:#7cc4ff;--info-bg:#0f2c44;--neutral:#b3bfce;--neutral-bg:#222c3d}}
:root[data-theme="dark"]{--bg:#0c111b;--surface:#131b29;--surface-2:#1a2435;--border:#2a3750;--text:#e6edf7;--muted:#9aa8bd;--accent:#7aa2ff;--accent-soft:#1e2c4d;--ok:#6ee7a8;--ok-bg:#123326;--warn:#f5c451;--warn-bg:#3a2b0c;--danger:#ff8f85;--danger-bg:#3d1715;--info:#7cc4ff;--info-bg:#0f2c44;--neutral:#b3bfce;--neutral-bg:#222c3d}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
code,pre{font-family:var(--mono);font-size:.86em}code{background:var(--surface-2);border:1px solid var(--border);border-radius:5px;padding:1px 5px;overflow-wrap:anywhere}
pre{margin:8px 0 0;padding:10px 12px;background:var(--surface-2);border:1px solid var(--border);border-radius:8px;overflow:auto;max-height:320px;white-space:pre-wrap;overflow-wrap:anywhere}
.topbar{position:sticky;top:0;z-index:5;display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;padding:10px clamp(12px,3vw,28px);background:var(--surface);border-bottom:1px solid var(--border)}
.brand{display:flex;align-items:center;gap:8px;font-weight:700}.dot{width:9px;height:9px;border-radius:50%;background:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
.toolbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.search{min-width:220px;flex:1 1 220px;padding:7px 10px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text);font:inherit}
.ghost-btn,.tab,.copy-btn{cursor:pointer;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);color:var(--text);font:inherit;padding:6px 10px}
.ghost-btn:hover,.tab:hover,.copy-btn:hover{border-color:var(--accent);color:var(--accent)}button:focus-visible,input:focus-visible,[data-card]:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.wrap{max-width:1180px;margin:0 auto;padding:18px clamp(12px,3vw,28px) 56px}.banner{margin:0 0 16px;padding:10px 14px;border:1px solid var(--border);border-left:4px solid var(--accent);border-radius:8px;background:var(--accent-soft);font-size:13px}
.hero{margin-bottom:18px}.hero h1{margin:0 0 6px;font-size:clamp(20px,3vw,27px);letter-spacing:-.02em}.hero-meta{display:flex;flex-wrap:wrap;gap:6px 16px;color:var(--muted);font-size:12.5px;margin-bottom:12px}
.tabs{display:flex;flex-wrap:wrap;gap:8px}.tab.is-active{background:var(--accent);border-color:var(--accent);color:#fff}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin-bottom:20px}.kpi{display:flex;flex-direction:column;gap:2px;padding:12px 14px;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);box-shadow:var(--shadow)}
.kpi-value{font-size:24px;font-weight:750;letter-spacing:-.02em;line-height:1.15}.kpi-label{font-size:11.5px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted)}
.panel{margin-bottom:26px}.panel.is-hidden,.card.is-hidden,tr.is-hidden{display:none!important}
.panel-head{display:flex;flex-wrap:wrap;gap:4px 12px;align-items:baseline;margin:0 0 12px}.panel-head h2{margin:0;font-size:18px;letter-spacing:-.01em}.panel-sub{color:var(--muted);font-size:12px;font-family:var(--mono)}
.group-title,.subhead{font-size:12.5px;text-transform:uppercase;letter-spacing:.07em;color:var(--muted);margin:16px 0 8px}.count{display:inline-block;min-width:18px;text-align:center;padding:1px 6px;border-radius:999px;background:var(--surface-2);border:1px solid var(--border);color:var(--text);font-size:11px}
.card,.evidence{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);box-shadow:var(--shadow);padding:14px 16px;margin:0 0 12px}
.card{transition:border-color .12s ease,box-shadow .12s ease}.card.is-focused,.card:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft),var(--shadow)}.card-head{display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:space-between;margin-bottom:8px}
.ticket-kind{font-size:11px;text-transform:uppercase;letter-spacing:.07em;color:var(--muted);font-weight:700}.ticket-id{font-size:12px}.question{margin:4px 0 8px;font-size:15.5px;line-height:1.4;overflow-wrap:anywhere}.summary{margin:6px 0 10px;overflow-wrap:anywhere}
.meta{display:flex;flex-wrap:wrap;gap:4px 14px;color:var(--muted);font-size:12px;margin:4px 0}.options,.findings ul{margin:6px 0 10px;padding-left:20px}.options li,.findings li{overflow-wrap:anywhere}
.fold{margin:8px 0}.fold summary{cursor:pointer;color:var(--accent);font-weight:600;font-size:12.5px;padding:2px 0}
.copy-row,.cli-row{display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:space-between;margin-top:8px;padding:8px 10px;background:var(--surface-2);border:1px solid var(--border);border-radius:8px}
.copy-row code,.cli-row code{background:transparent;border:0;padding:0;font-size:12.5px;overflow-wrap:anywhere}.copy-row .prompt{flex:1 1 260px}.copy-actions{display:inline-flex;flex-wrap:wrap;gap:6px;flex:none}.copy-btn{white-space:nowrap;flex:none;padding:4px 10px;font-size:12px}.copy-btn.is-copied{border-color:var(--ok);color:var(--ok)}
.pill,.verdict-pill{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:999px;border:1px solid transparent;font-size:11.5px;font-weight:650;line-height:1.5;white-space:nowrap;font-family:var(--mono)}
.verdict-pill{text-transform:uppercase;letter-spacing:.05em}.pill-kind{font-size:9px;text-transform:uppercase;letter-spacing:.08em;opacity:.72;font-weight:700}
.pill.ok,.verdict-pill.ok{background:var(--ok-bg);color:var(--ok)}.pill.warn,.verdict-pill.warn{background:var(--warn-bg);color:var(--warn)}.pill.danger,.verdict-pill.danger{background:var(--danger-bg);color:var(--danger)}.pill.info,.verdict-pill.info{background:var(--info-bg);color:var(--info)}
.pill.neutral,.verdict-pill.neutral{background:var(--neutral-bg);color:var(--neutral)}.pill-exec{border-radius:7px;box-shadow:inset 0 0 0 1px var(--border)}
.chips{display:flex;flex-wrap:wrap;gap:5px}.chip{display:inline-block;padding:2px 8px;border-radius:999px;background:var(--accent-soft);color:var(--accent);font-size:11.5px;font-family:var(--mono);overflow-wrap:anywhere}
.table-wrap{overflow-x:auto;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);box-shadow:var(--shadow)}table{width:100%;border-collapse:collapse;min-width:820px}
th{text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);padding:10px 12px;background:var(--surface-2);border-bottom:1px solid var(--border)}td{padding:11px 12px;border-bottom:1px solid var(--border);vertical-align:top}
tbody tr:last-child td{border-bottom:0}tbody tr:focus{outline:2px solid var(--accent);outline-offset:-2px}
.thread-title{font-weight:650;overflow-wrap:anywhere}.thread-id,.goal,.cwd{font-size:12px;color:var(--muted);margin-top:2px;overflow-wrap:anywhere}.goal{color:var(--text)}.muted{color:var(--muted)}
.empty{padding:22px 16px;border:1px dashed var(--border);border-radius:var(--radius);background:var(--surface);color:var(--muted);text-align:center}.findings{margin:10px 0;padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2)}
.findings.blocking{border-left:3px solid var(--danger)}.findings-title{font-size:12.5px;font-weight:700}.linked-evidence{margin-top:12px}.linked-evidence .evidence{margin-top:8px;box-shadow:none;background:var(--surface-2)}.evidence-head{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
@media (max-width:720px){.search{min-width:0;width:100%}.toolbar{width:100%}.card,.evidence{padding:12px}th,td{padding:8px 10px}}
"""
_JS = """
(function () {
  'use strict';
  const root = document.documentElement, search = document.getElementById('search'), toggle = document.getElementById('theme-toggle');
  const themeKey = 'relaypass-workbench-theme';
  const isDark = () => {
    const explicit = root.getAttribute('data-theme');
    return explicit ? explicit === 'dark' : !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
  };
  const syncToggle = () => {
    if (!toggle) return;
    toggle.setAttribute('aria-pressed', isDark() ? 'true' : 'false');
    toggle.textContent = isDark() ? 'Light' : 'Dark';
  };
  try { const saved = localStorage.getItem(themeKey); if (saved === 'light' || saved === 'dark') root.setAttribute('data-theme', saved); } catch (err) { /* ignore */ }
  syncToggle();
  if (toggle) toggle.addEventListener('click', () => {
    const next = isDark() ? 'light' : 'dark';
    root.setAttribute('data-theme', next);
    try { localStorage.setItem(themeKey, next); } catch (err) { /* ignore */ }
    syncToggle();
  });
  const tabs = Array.from(document.querySelectorAll('.tab[data-filter]')), panels = Array.from(document.querySelectorAll('.panel[data-section]'));
  tabs.forEach((tab) => tab.addEventListener('click', () => {
    const filter = tab.getAttribute('data-filter') || 'all';
    tabs.forEach((item) => {
      item.classList.toggle('is-active', item === tab);
      item.setAttribute('aria-pressed', item === tab ? 'true' : 'false');
    });
    panels.forEach((panel) => panel.classList.toggle('is-hidden', filter !== 'all' && panel.getAttribute('data-section') !== filter));
  }));
  if (search) search.addEventListener('input', () => {
    const query = search.value.trim().toLowerCase();
    document.querySelectorAll('[data-card]').forEach((card) => {
      card.classList.toggle('is-hidden', query !== '' && !(card.textContent || '').toLowerCase().includes(query));
    });
  });
  document.addEventListener('keydown', (event) => {
    const target = event.target || {}, tag = (target.tagName || '').toLowerCase();
    const editing = ['input', 'textarea', 'select'].includes(tag) || target.isContentEditable;
    const key = (event.key || '').toLowerCase();
    if (key === '/' && !editing) {
      if (search) { event.preventDefault(); search.focus(); if (search.select) search.select(); }
      return;
    }
    if (editing || event.ctrlKey || event.metaKey || event.altKey || (key !== 'j' && key !== 'k')) return;
    const cards = Array.from(document.querySelectorAll('[data-card]')).filter((card) => card.offsetParent !== null && !card.classList.contains('is-hidden'));
    if (!cards.length) return;
    event.preventDefault();
    let index = cards.indexOf(document.activeElement);
    index = index === -1 ? (key === 'j' ? 0 : cards.length - 1) : (index + (key === 'j' ? 1 : -1) + cards.length) % cards.length;
    cards.forEach((card) => card.classList.remove('is-focused'));
    const focused = cards[index];
    focused.classList.add('is-focused');
    if (focused.focus) focused.focus();
    if (focused.scrollIntoView) focused.scrollIntoView({ block: 'nearest' });
  });
  const fallbackCopy = (text) => {
    const area = Object.assign(document.createElement('textarea'), { value: text, readOnly: true });
    area.style.cssText = 'position:fixed;opacity:0';
    document.body.appendChild(area);
    area.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (err) { ok = false; }
    document.body.removeChild(area);
    return ok;
  };
  const copyText = (text) => navigator.clipboard && navigator.clipboard.writeText
    ? navigator.clipboard.writeText(text).then(() => true, () => fallbackCopy(text))
    : Promise.resolve(fallbackCopy(text));
  document.addEventListener('click', (event) => {
    const button = event.target && event.target.closest ? event.target.closest('.copy-btn') : null;
    if (!button) return;
    copyText(button.dataset.copy || '').then((ok) => {
      button.classList.toggle('is-copied', ok);
      button.textContent = ok ? 'Copied' : 'Copy failed';
      window.setTimeout(() => { button.classList.remove('is-copied'); button.textContent = button.dataset.label || 'Copy'; }, 1400);
    });
  });
})();
"""


def render_workbench_html(snapshot: dict[str, Any], *, title: str = "relaypass · Read-Only Workbench Prototype") -> str:
    data = normalize_workbench_snapshot(snapshot)
    safe_title = _esc(title)
    safe_generated = _esc(data.get("generated_at"))
    safe_schema = _esc(data.get("schema_version"))
    sections = "\n".join([_render_kpis(data), _render_inbox(data), _render_threads(data), _render_reviews(data)])
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{safe_title}</title>\n"
        f"<style>\n{_CSS}\n</style>\n</head>\n<body>\n"
        f"{_HEADER}\n"
        '<main class="wrap">\n'
        f"{_BANNER}\n"
        '<section class="hero">\n'
        f"<h1>{safe_title}</h1>\n"
        f'<div class="hero-meta"><span>Generated <code>{safe_generated}</code></span>'
        f'<span>Schema <code>{safe_schema}</code></span></div>\n'
        f"{_render_tabs()}\n"
        "</section>\n"
        f"{sections}\n"
        "</main>\n"
        f"<script>\n{_JS}\n</script>\n"
        "</body>\n</html>\n"
    )
