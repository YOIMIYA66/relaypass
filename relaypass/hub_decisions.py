"""Transactional decision-ticket lifecycle helpers for the Hub SQLite store."""

from __future__ import annotations

import re
import sqlite3
from typing import Any, Callable

from .core import RelayError, utc_now
from .hub_threads import (
    MAX_MESSAGE_BYTES,
    MESSAGE_KINDS,
    MESSAGE_ROLES,
    _decision_dict,
    _dumps,
    _insert,
    _list_field,
    _loads,
    _merge_unique,
    _message_dict,
    _new_id,
    _require_text,
    _scalar,
    _string_list,
    _update,
    _validate_id,
    _validate_state,
)


COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
MAX_SCOPE_PATHS = 200


def _require_str(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise RelayError("invalid_args", f"{label} must be a string")
    return value


def validate_commit_sha(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not COMMIT_SHA_RE.fullmatch(value):
        raise RelayError("invalid_args", f"{label} must be a 7-40 character hex git commit SHA")
    return value


def validate_scope_paths(raw: Any, label: str = "scope_paths") -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not raw:
        raise RelayError("invalid_args", f"{label} must be a non-empty list of repository-relative paths")
    if len(raw) > MAX_SCOPE_PATHS:
        raise RelayError("invalid_args", f"{label} exceeds maximum of {MAX_SCOPE_PATHS} paths")
    normalized: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise RelayError("invalid_args", f"{label} entries must be non-empty repository-relative paths")
        text = item.strip()
        if (
            not text.isprintable()
            or "\x00" in text
            or ":" in text
            or text.startswith(("/", "\\", "-"))
        ):
            raise RelayError("invalid_args", f"Invalid repository-relative path in {label}: {item!r}")
        parts = [part for part in text.replace("\\", "/").split("/") if part not in ("", ".")]
        if not parts or any(part == ".." for part in parts):
            raise RelayError("invalid_args", f"Invalid repository-relative path in {label}: {item!r}")
        normalized.append("/".join(parts))
    return list(dict.fromkeys(normalized))


def _validate_idempotency_key(key: str | None) -> str | None:
    if key is None:
        return None
    if (not isinstance(key, str) or not 1 <= len(key) <= 128
            or any(ch.isspace() or not ch.isprintable() for ch in key)):
        raise RelayError("invalid_args", "idempotency_key must be 1..128 printable non-whitespace chars")
    return key


def _unique_ids(raw: Any, label: str) -> list[str]:
    return [_validate_id(item, label) for item in dict.fromkeys(_string_list(raw, label))]


def _cancel_row(conn: sqlite3.Connection, decision_id: str, *, decided_by: str, rationale: str, now: str) -> None:
    _update(conn, "decisions", "decision_id", decision_id, {
        "status": "cancelled", "decided_by": decided_by, "rationale": rationale, "resolved_at": now,
    })


def cancel_decision(
    conn: sqlite3.Connection,
    decision_id: str,
    *,
    cancelled_by: str = "coordinator",
    reason: str = "",
    next_state: str = "planning",
) -> dict[str, Any]:
    decision_id = _validate_id(decision_id, "decision_id")
    _require_text(cancelled_by, "cancelled_by")
    _require_str(reason, "reason")
    _validate_state(next_state, "next_state")
    row = conn.execute("SELECT * FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()
    if row is None:
        raise RelayError("decision_not_found", f"Decision {decision_id!r} not found")
    if row["status"] != "pending":
        raise RelayError("decision_not_pending", f"Decision {decision_id!r} is {row['status']}")
    now = utc_now()
    _cancel_row(conn, decision_id, decided_by=cancelled_by, rationale=reason, now=now)
    thread_id = row["thread_id"]
    remaining = _scalar(conn, "SELECT COUNT(*) FROM decisions WHERE thread_id=? AND status='pending'", (thread_id,))
    trow = conn.execute("SELECT * FROM threads WHERE thread_id=?", (thread_id,)).fetchone()
    thread_state: str | None = None
    if trow is not None:
        thread_state = trow["state"]
        values: dict[str, Any] = {"updated_at": now}
        if thread_state == "waiting_decision" and remaining == 0:
            thread_state = next_state
            values["state"] = next_state
        _update(conn, "threads", "thread_id", thread_id, values)
    saved = conn.execute("SELECT * FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()
    out = _decision_dict(saved)
    out["thread_state"] = thread_state
    out["remaining_pending_decisions"] = remaining
    return out


def create_decision(
    conn: sqlite3.Connection,
    *,
    thread_id: str,
    question: str,
    requested_by: str,
    options: list[str],
    context_packet: str,
    diff_excerpt: str,
    job_id: str | None,
    decision_id: str,
    supersede_decision_ids: list[str] | None = None,
    review_target: str | None = None,
    scope_paths: list[str] | None = None,
) -> list[str]:
    validated_target = validate_commit_sha(review_target, "review_target")
    validated_scope = validate_scope_paths(scope_paths, "scope_paths")
    superseded = _unique_ids(supersede_decision_ids, "supersede_decision_ids")
    if decision_id in superseded:
        raise RelayError("invalid_args", "Decision cannot supersede itself")
    for sid in superseded:
        row = conn.execute("SELECT * FROM decisions WHERE decision_id=?", (sid,)).fetchone()
        if row is None:
            raise RelayError("decision_not_found", f"Decision {sid!r} not found")
        if row["thread_id"] != thread_id:
            raise RelayError("invalid_args", f"Decision {sid!r} belongs to another thread")
        if row["status"] != "pending":
            raise RelayError("decision_not_pending", f"Decision {sid!r} is {row['status']}")
    now = utc_now()
    for sid in superseded:
        _cancel_row(conn, sid, decided_by=requested_by, rationale=f"Superseded by {decision_id}", now=now)
    try:
        _insert(conn, "decisions", {
            "decision_id": decision_id, "thread_id": thread_id, "job_id": job_id, "status": "pending",
            "question": question, "options_json": _dumps(options), "context_packet": context_packet,
            "diff_excerpt": diff_excerpt, "decision": None, "requested_by": requested_by, "rationale": None,
            "must_preserve_json": _dumps([]), "decided_by": None, "created_at": now, "resolved_at": None,
            "review_target": validated_target, "scope_paths_json": _dumps(validated_scope),
        })
    except sqlite3.IntegrityError as exc:
        raise RelayError("decision_exists", f"Decision {decision_id!r} already exists") from exc
    _update(conn, "threads", "thread_id", thread_id, {"state": "waiting_decision", "updated_at": now})
    return superseded


def _submit_params(
    decision_id: str,
    *,
    decision: str,
    decided_by: str,
    rationale: str,
    must_preserve: list[str] | None,
    next_state: str,
    message_body: str | None,
    message_sender: str | None,
    message_role: str,
    message_kind: str,
    artifact_refs: list[str] | None,
    idempotency_key: str | None,
    cancel_decision_ids: list[str] | None,
) -> dict[str, Any]:
    decision_id = _validate_id(decision_id, "decision_id")
    decision = _require_text(decision, "decision")
    decided_by = _require_text(decided_by, "decided_by")
    rationale = _require_str(rationale, "rationale")
    _validate_state(next_state, "next_state")
    new_preserve = _string_list(must_preserve, "must_preserve")
    key = _validate_idempotency_key(idempotency_key)
    refs = _string_list(artifact_refs, "artifact_refs")
    sender: str | None = None
    if message_body is not None:
        _require_text(message_body, "message_body")
        if len(message_body.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise RelayError("invalid_args", f"Message body exceeds {MAX_MESSAGE_BYTES} bytes")
        if message_role not in MESSAGE_ROLES:
            raise RelayError("invalid_args", f"Invalid role {message_role!r}")
        if message_kind not in MESSAGE_KINDS:
            raise RelayError("invalid_args", f"Invalid kind {message_kind!r}")
        sender = _require_text(message_sender if message_sender is not None else decided_by, "message_sender")
    cancel_ids = _unique_ids(cancel_decision_ids, "cancel_decision_ids")
    if decision_id in cancel_ids:
        raise RelayError("invalid_args", "Decision cannot cancel itself")
    return {
        "decision_id": decision_id, "decision": decision, "decided_by": decided_by, "rationale": rationale,
        "next_state": next_state, "new_preserve": new_preserve, "idempotency_key": key, "refs": refs,
        "message_body": message_body, "sender": sender, "message_role": message_role,
        "message_kind": message_kind, "cancel_ids": cancel_ids,
    }


def _write_message(conn: sqlite3.Connection, thread_id: str, params: dict[str, Any], now: str) -> str:
    key = params["idempotency_key"]
    body = params["message_body"]
    sender, role, kind, refs = params["sender"], params["message_role"], params["message_kind"], params["refs"]
    if key is not None:
        existing = conn.execute(
            "SELECT * FROM messages WHERE thread_id=? AND idempotency_key=?", (thread_id, key)).fetchone()
        if existing is not None:
            actual = (existing["sender"], existing["role"], existing["kind"], existing["recipient"],
                      existing["body"], _list_field(existing, "artifact_refs_json"))
            if actual != (sender, role, kind, None, body, refs):
                raise RelayError("idempotency_conflict", "Idempotency key reused with different payload")
            return str(existing["message_id"])
    seq = _scalar(conn, "SELECT COALESCE(MAX(seq), 0) + 1 FROM messages WHERE thread_id=?", (thread_id,))
    msg_id = _new_id("msg")
    _insert(conn, "messages", {
        "message_id": msg_id, "thread_id": thread_id, "seq": seq, "sender": sender, "role": role,
        "kind": kind, "recipient": None, "body": body, "artifact_refs_json": _dumps(refs),
        "idempotency_key": key, "created_at": now,
    })
    return msg_id


def _canonical_submit_payload(params: dict[str, Any]) -> dict[str, Any]:
    has_msg = params["message_body"] is not None
    return {
        "decision": params["decision"],
        "decided_by": params["decided_by"],
        "rationale": params["rationale"],
        "must_preserve": list(dict.fromkeys(params["new_preserve"])),
        "next_state": params["next_state"],
        "message_body": params["message_body"],
        "message_sender": params["sender"] if has_msg else None,
        "message_role": params["message_role"] if has_msg else None,
        "message_kind": params["message_kind"] if has_msg else None,
        "artifact_refs": list(params["refs"]),
        "cancel_decision_ids": list(params["cancel_ids"]),
    }


def _load_replay_payload(row: sqlite3.Row) -> dict[str, Any]:
    raw = row["idempotency_payload_json"]
    if not isinstance(raw, str):
        raise RelayError("idempotency_conflict", "Idempotency key reused with different payload")
    try:
        payload = _loads(raw)
    except (ValueError, TypeError) as exc:
        raise RelayError("idempotency_conflict", "Idempotency key reused with different payload") from exc
    if not isinstance(payload, dict):
        raise RelayError("idempotency_conflict", "Idempotency key reused with different payload")
    return payload


def _replay_message_matches(conn: sqlite3.Connection, row: sqlite3.Row, params: dict[str, Any]) -> bool:
    msg_id = row["message_id"]
    body = params["message_body"]
    if body is None:
        return msg_id is None
    if msg_id is None:
        return False
    mrow = conn.execute("SELECT * FROM messages WHERE message_id=?", (msg_id,)).fetchone()
    if mrow is None:
        return False
    expected = (params["sender"], params["message_role"], params["message_kind"], body, params["refs"])
    actual = (mrow["sender"], mrow["role"], mrow["kind"], mrow["body"],
              _list_field(mrow, "artifact_refs_json"))
    return actual == expected


def latest_resolved_decision(conn: sqlite3.Connection, thread_id: str) -> dict[str, Any] | None:
    thread_id = _validate_id(thread_id, "thread_id")
    row = conn.execute(
        "SELECT * FROM decisions WHERE thread_id=? AND status='resolved' "
        "ORDER BY COALESCE(resolved_at, '') DESC, decision_id DESC LIMIT 1",
        (thread_id,),
    ).fetchone()
    return _decision_dict(row) if row is not None else None


def _decision_result(
    conn: sqlite3.Connection,
    decision_id: str,
    thread_id: str,
    *,
    cancel_ids: list[str],
    message_id: str | None,
    deduplicated: bool,
) -> dict[str, Any]:
    drow = conn.execute("SELECT * FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()
    trow = conn.execute("SELECT * FROM threads WHERE thread_id=?", (thread_id,)).fetchone()
    remaining = _scalar(conn, "SELECT COUNT(*) FROM decisions WHERE thread_id=? AND status='pending'", (thread_id,))
    mrow = None
    if message_id is not None:
        mrow = conn.execute("SELECT * FROM messages WHERE message_id=?", (message_id,)).fetchone()
    out = _decision_dict(drow)
    out["thread_state"] = trow["state"] if trow is not None else None
    out["remaining_pending_decisions"] = remaining
    out["cancelled_decision_ids"] = list(cancel_ids)
    out["message"] = _message_dict(mrow) if mrow is not None else None
    out["deduplicated"] = deduplicated
    out["writeback_verified"] = True
    return out


def submit_decision(
    conn: sqlite3.Connection,
    decision_id: str,
    *,
    decision: str,
    decided_by: str,
    rationale: str = "",
    must_preserve: list[str] | None = None,
    next_state: str = "planning",
    message_body: str | None = None,
    message_sender: str | None = None,
    message_role: str = "reviewer",
    message_kind: str = "review",
    artifact_refs: list[str] | None = None,
    idempotency_key: str | None = None,
    cancel_decision_ids: list[str] | None = None,
    pre_resolve_check: Callable[[sqlite3.Connection, sqlite3.Row], None] | None = None,
) -> dict[str, Any]:
    params = _submit_params(
        decision_id, decision=decision, decided_by=decided_by, rationale=rationale,
        must_preserve=must_preserve, next_state=next_state, message_body=message_body,
        message_sender=message_sender, message_role=message_role, message_kind=message_kind,
        artifact_refs=artifact_refs, idempotency_key=idempotency_key,
        cancel_decision_ids=cancel_decision_ids)
    decision_id = params["decision_id"]
    row = conn.execute("SELECT * FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()
    if row is None:
        raise RelayError("decision_not_found", f"Decision {decision_id!r} not found")
    thread_id = row["thread_id"]
    if row["status"] != "pending":
        key = params["idempotency_key"]
        if key is None or row["status"] != "resolved" or row["idempotency_key"] != key:
            raise RelayError("decision_not_pending", f"Decision {decision_id!r} is {row['status']}")
        saved_payload = _load_replay_payload(row)
        if saved_payload != _canonical_submit_payload(params) or not _replay_message_matches(conn, row, params):
            raise RelayError("idempotency_conflict", "Idempotency key reused with different payload")
        return _decision_result(conn, decision_id, thread_id,
                                cancel_ids=saved_payload["cancel_decision_ids"],
                                message_id=row["message_id"], deduplicated=True)
    now = utc_now()
    if params["idempotency_key"] is not None:
        dup = conn.execute(
            "SELECT 1 FROM decisions WHERE thread_id=? AND idempotency_key=? AND decision_id<>?",
            (thread_id, params["idempotency_key"], decision_id)).fetchone()
        if dup is not None:
            raise RelayError("idempotency_conflict", "Idempotency key reused on another decision")
    for cid in params["cancel_ids"]:
        crow = conn.execute("SELECT * FROM decisions WHERE decision_id=?", (cid,)).fetchone()
        if crow is None:
            raise RelayError("decision_not_found", f"Decision {cid!r} not found")
        if crow["thread_id"] != thread_id:
            raise RelayError("invalid_args", f"Decision {cid!r} belongs to another thread")
        if crow["status"] != "pending":
            raise RelayError("decision_not_pending", f"Decision {cid!r} is {crow['status']}")
    if pre_resolve_check is not None:
        pre_resolve_check(conn, row)
    msg_id: str | None = None
    if params["message_body"] is not None:
        msg_id = _write_message(conn, thread_id, params, now)
    for cid in params["cancel_ids"]:
        _cancel_row(conn, cid, decided_by=params["decided_by"],
                    rationale=f"Superseded by {decision_id}", now=now)
    merged_dec = _merge_unique(_list_field(row, "must_preserve_json"), params["new_preserve"])
    payload_json = _dumps(_canonical_submit_payload(params)) if params["idempotency_key"] is not None else None
    _update(conn, "decisions", "decision_id", decision_id, {
        "status": "resolved", "decision": params["decision"], "rationale": params["rationale"],
        "must_preserve_json": _dumps(merged_dec), "decided_by": params["decided_by"],
        "resolved_at": now, "idempotency_key": params["idempotency_key"], "message_id": msg_id,
        "idempotency_payload_json": payload_json,
    })
    trow = conn.execute("SELECT * FROM threads WHERE thread_id=?", (thread_id,)).fetchone()
    if trow is not None:
        merged_thread = _merge_unique(_list_field(trow, "must_preserve_json"), params["new_preserve"])
        new_state = trow["state"]
        remaining = _scalar(
            conn, "SELECT COUNT(*) FROM decisions WHERE thread_id=? AND status='pending'", (thread_id,))
        if new_state == "waiting_decision" and remaining == 0:
            new_state = params["next_state"]
        _update(conn, "threads", "thread_id", thread_id, {
            "state": new_state, "must_preserve_json": _dumps(merged_thread), "updated_at": now,
        })
    return _decision_result(conn, decision_id, thread_id, cancel_ids=params["cancel_ids"],
                            message_id=msg_id, deduplicated=False)
