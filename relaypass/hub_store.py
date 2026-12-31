"""SQLite Hub collaboration state and mailbox."""
from __future__ import annotations

import re
import sqlite3
from contextlib import nullcontext
from typing import Any, Callable

from . import hub_decisions
from .core import RelayError, extract_blocking_findings, utc_now
from .hub_artifacts import ArtifactStore
from .hub_threads import (
    COLLAB_STATES as COLLAB_STATES,
    DECISION_STATES as DECISION_STATES,
    APPROVAL_STATES as APPROVAL_STATES,
    MESSAGE_ROLES as MESSAGE_ROLES,
    MESSAGE_KINDS as MESSAGE_KINDS,
    MAX_MESSAGE_BYTES as MAX_MESSAGE_BYTES,
    MAX_CONTEXT_PACKET_BYTES as MAX_CONTEXT_PACKET_BYTES,
    MAX_DIFF_EXCERPT_BYTES as MAX_DIFF_EXCERPT_BYTES,
    HUB_ID_RE as HUB_ID_RE,
    _SCHEMA as _SCHEMA,
    _THREAD_COUNTS_SQL as _THREAD_COUNTS_SQL,
    _new_id as _new_id,
    _iso_after as _iso_after,
    _dumps as _dumps,
    _loads as _loads,
    _list_field as _list_field,
    _require_text as _require_text,
    _require_int as _require_int,
    _string_list as _string_list,
    _merge_unique as _merge_unique,
    _validate_state as _validate_state,
    _validate_job_id as _validate_job_id,
    _validate_id as _validate_id,
    _opt_id as _opt_id,
    _opt_job_id as _opt_job_id,
    _insert as _insert,
    _update as _update,
    _where as _where,
    _list_sql as _list_sql,
    _scalar as _scalar,
    _normalize_path as _normalize_path,
    _paths_overlap as _paths_overlap,
    _row_dict as _row_dict,
    _thread_dict as _thread_dict,
    _message_dict as _message_dict,
    _decision_dict as _decision_dict,
    _review_dict as _review_dict,
    _approval_dict as _approval_dict,
    _reservation_dict as _reservation_dict,
    _canonical as _canonical,
)


_BLOCKED_APPLY_STATES = frozenset({
    "cancelling", "cancelled", "reverted", "gate_failed", "verify_failed",
    "review_failed", "error", "running", "blocked",
})


def _latest_worker_round(job: dict[str, Any]) -> tuple[dict[str, Any] | None, int]:
    rounds = job.get("rounds")
    if not isinstance(rounds, list):
        return None, -1
    for idx in range(len(rounds) - 1, -1, -1):
        item = rounds[idx]
        if isinstance(item, dict) and item.get("kind") in ("worker", "fix"):
            return item, idx
    for idx in range(len(rounds) - 1, -1, -1):
        item = rounds[idx]
        if isinstance(item, dict) and isinstance(item.get("gate"), dict):
            return item, idx
    return None, -1


def _gate_passed(round_record: dict[str, Any] | None) -> bool:
    gate = round_record.get("gate") if isinstance(round_record, dict) else None
    return isinstance(gate, dict) and gate.get("passed") is True


def _verify_required_and_failed(job: dict[str, Any]) -> bool:
    if job.get("enforce_verify") is not True:
        return False
    verify = job.get("last_verify")
    return not (isinstance(verify, dict) and verify.get("passed") is True)


def mechanical_failure_blocks_state(job: dict[str, Any]) -> bool:
    if job.get("state") in ("gate_failed", "verify_failed"):
        return True
    latest, _ = _latest_worker_round(job)
    if latest is not None:
        gate = latest.get("gate")
        if isinstance(gate, dict) and gate.get("passed") is not True:
            return True
    return _verify_required_and_failed(job)


def _blocking_review_unresolved(job: dict[str, Any]) -> bool:
    if job.get("state") == "changes_requested":
        return True
    review = job.get("last_review")
    if not isinstance(review, dict) or review.get("verdict") != "CHANGES_REQUESTED":
        return False
    blocking = review.get("blocking_findings")
    if isinstance(blocking, list) and blocking:
        return True
    findings = review.get("findings")
    return isinstance(findings, list) and bool(extract_blocking_findings(findings))


def _newer_passing_round(job: dict[str, Any], latest: dict[str, Any] | None, idx: int) -> bool:
    if not _gate_passed(latest):
        return False
    recorded = job.get("review_rounds_count")
    if isinstance(recorded, int) and not isinstance(recorded, bool):
        return idx >= recorded
    rounds = job.get("rounds")
    if isinstance(rounds, list):
        review_idxs = [
            i for i, item in enumerate(rounds)
            if isinstance(item, dict) and item.get("kind") in ("review", "review_clarify")
        ]
        if review_idxs and idx > max(review_idxs):
            return True
    review = job.get("last_review")
    if isinstance(review, dict) and latest is not None:
        round_ts, review_ts = latest.get("timestamp"), review.get("reviewed_at")
        if isinstance(round_ts, str) and isinstance(review_ts, str) and round_ts > review_ts:
            return True
    return False


def assert_job_mechanically_applicable(job: dict[str, Any]) -> None:
    """Fail closed unless the job's latest mechanical evidence permits apply/accept."""
    job_id, state = job.get("job_id"), job.get("state")
    if state in _BLOCKED_APPLY_STATES:
        raise RelayError("job_not_applicable", f"Job {job_id!r} is {state!r} and cannot be applied or accepted")
    latest, idx = _latest_worker_round(job)
    if latest is not None and not _gate_passed(latest):
        raise RelayError("job_not_applicable", f"Job {job_id!r} latest worker round lacks a passing mechanical gate")
    if _verify_required_and_failed(job):
        raise RelayError("job_not_applicable", f"Job {job_id!r} enforced verification has not passed")
    if _blocking_review_unresolved(job) and not _newer_passing_round(job, latest, idx):
        raise RelayError("job_not_applicable", f"Job {job_id!r} has unresolved blocking review or changes requested")


class HubStore(ArtifactStore):
    """Local WAL store for threads, artifacts, messages and tickets."""

    def _extra_schema(self, conn: sqlite3.Connection) -> None:
        super()._extra_schema(conn)
        conn.execute("""CREATE TABLE IF NOT EXISTS diff_annotations (
            annotation_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, path TEXT NOT NULL,
            side TEXT NOT NULL CHECK(side IN ('old','new')), line INTEGER NOT NULL CHECK(line >= 1),
            severity TEXT NOT NULL DEFAULT 'P1' CHECK(severity IN ('P0','P1','P2','P3')),
            behavior_tag TEXT NOT NULL DEFAULT '', comment TEXT NOT NULL, line_excerpt TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','submitted','resolved')),
            author TEXT NOT NULL DEFAULT 'workbench', submitted_review_id TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_annotations_job ON diff_annotations(job_id,status,path,line)")
        for event in ("INSERT", "UPDATE", "DELETE"):
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS revision_annotations_{event}
                AFTER {event} ON diff_annotations BEGIN UPDATE hub_revision SET revision=revision+1 WHERE id=1; END""")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(decisions)")}
        if "idempotency_key" not in columns:
            conn.execute("ALTER TABLE decisions ADD COLUMN idempotency_key TEXT")
        if "message_id" not in columns:
            conn.execute("ALTER TABLE decisions ADD COLUMN message_id TEXT")
        if "idempotency_payload_json" not in columns:
            conn.execute("ALTER TABLE decisions ADD COLUMN idempotency_payload_json TEXT")
        if "review_target" not in columns:
            conn.execute("ALTER TABLE decisions ADD COLUMN review_target TEXT")
        if "scope_paths_json" not in columns:
            conn.execute("ALTER TABLE decisions ADD COLUMN scope_paths_json TEXT NOT NULL DEFAULT '[]'")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_decisions_thread_idempotency "
            "ON decisions(thread_id, idempotency_key) WHERE idempotency_key IS NOT NULL")

    def create_diff_annotation(
        self, job_id: str, *, path: str, line: int, comment: str, side: str = "new",
        severity: str = "P1", behavior_tag: str = "", line_excerpt: str = "", author: str = "workbench",
    ) -> dict[str, Any]:
        _validate_job_id(job_id)
        _require_int(line, "line", 1)
        for value, cap in ((path, 512), (comment, 2000), (behavior_tag, 48), (line_excerpt, 512), (author, 120)):
            if not isinstance(value, str) or len(value) > cap or re.search(r"[\x00\ud800-\udfff]", value):
                raise RelayError("invalid_args", "Invalid or overlong annotation text")
        if (not path.isprintable() or path.startswith(("/", "\\")) or ":" in path or path != path.strip()
                or any(part.strip() == ".." for part in path.replace("\\", "/").split("/"))):
            raise RelayError("invalid_args", "Expected a repository-relative path")
        path = _normalize_path(path)
        if line > 2**63 - 1 or side not in ("old", "new") or severity not in ("P0", "P1", "P2", "P3"):
            raise RelayError("invalid_args", "Invalid line, side or severity")
        if behavior_tag and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", behavior_tag):
            raise RelayError("invalid_args", "Invalid behavior_tag")
        now = utc_now()
        row = {
            "annotation_id": _new_id("ann"), "job_id": job_id, "path": path, "line": line,
            "side": side, "severity": severity, "behavior_tag": behavior_tag,
            "comment": _require_text(comment, "comment").strip(), "line_excerpt": line_excerpt,
            "author": _require_text(author, "author").strip(), "status": "open",
            "submitted_review_id": None, "created_at": now, "updated_at": now,
        }
        with self._connect(write=True) as conn:
            _insert(conn, "diff_annotations", row)
        return row

    def list_diff_annotations(self, job_id: str | None = None, *, status: str | None = None,
                              limit: int = 200) -> list[dict[str, Any]]:
        _require_int(limit, "limit")
        if status not in (None, "open", "submitted", "resolved"):
            raise RelayError("invalid_args", "Invalid annotation status")
        sql, params = _list_sql("diff_annotations", [("job_id", _opt_job_id(job_id)), ("status", status)],
                                "path,line,created_at,annotation_id", limit)
        return [dict(row) for row in self._fetch_all(sql, tuple(params))]

    def delete_diff_annotation(self, job_id: str, annotation_id: str) -> dict[str, Any]:
        key = (_validate_job_id(job_id), _validate_id(annotation_id, "annotation_id"))
        with self._connect(write=True) as conn:
            row = conn.execute("SELECT * FROM diff_annotations WHERE job_id=? AND annotation_id=?", key).fetchone()
            if row is None:
                raise RelayError("annotation_not_found", "Annotation not found")
            if row["status"] != "open":
                raise RelayError("annotation_not_open", "Only open annotations may be deleted")
            conn.execute("DELETE FROM diff_annotations WHERE job_id=? AND annotation_id=?", key)
            return dict(row)

    def mark_diff_annotations_submitted(
        self, job_id: str, annotation_ids: list[str], review_id: str, *, _conn: sqlite3.Connection | None = None,
    ) -> int:
        _validate_job_id(job_id)
        _validate_id(review_id, "review_id")
        if not isinstance(annotation_ids, list) or not annotation_ids:
            raise RelayError("invalid_args", "Expected non-empty annotation_ids")
        ids = [_validate_id(a, "annotation_id") for a in annotation_ids]
        if len(set(ids)) != len(ids):
            raise RelayError("annotation_conflict", "Selection must contain distinct open annotations for this job")
        now = utc_now()
        with self._connect(write=True) if _conn is None else nullcontext(_conn) as conn:
            placeholders = ",".join("?" * len(ids))
            rows = conn.execute(
                f"SELECT annotation_id, status, submitted_review_id FROM diff_annotations "
                f"WHERE job_id=? AND annotation_id IN ({placeholders})",
                (job_id, *ids),
            ).fetchall()
            by_id = {row["annotation_id"]: row for row in rows}
            to_update: list[str] = []
            for aid in ids:
                row = by_id.get(aid)
                if row is None or (row["status"] != "open" and not (
                    row["status"] == "submitted" and row["submitted_review_id"] == review_id
                )):
                    raise RelayError("annotation_conflict", "Selection must contain distinct open annotations for this job")
                if row["status"] == "open":
                    to_update.append(aid)
            if to_update:
                conn.executemany(
                    "UPDATE diff_annotations SET status='submitted', submitted_review_id=?, updated_at=? "
                    "WHERE job_id=? AND annotation_id=? AND status='open'",
                    ((review_id, now, job_id, aid) for aid in to_update),
                )
            return len(to_update)

    def post_message(self, thread_id: str, *, sender: str, role: str, body: str, kind: str = "message",
                     recipient: str | None = None, artifact_refs: list[str] | None = None,
                     idempotency_key: str | None = None) -> dict[str, Any]:
        thread_id = self.validate_id(thread_id, "thread_id")
        _require_text(sender, "sender")
        _require_text(body, "body")
        if role not in MESSAGE_ROLES:
            raise RelayError("invalid_args", f"Invalid role {role!r}")
        if kind not in MESSAGE_KINDS:
            raise RelayError("invalid_args", f"Invalid kind {kind!r}")
        if len(body.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise RelayError("invalid_args", f"Message body exceeds {MAX_MESSAGE_BYTES} bytes")
        refs = _string_list(artifact_refs, "artifact_refs")
        if idempotency_key is not None:
            if (not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128
                    or any(ch.isspace() or not ch.isprintable() for ch in idempotency_key)):
                raise RelayError("invalid_args", "idempotency_key must be 1..128 printable non-whitespace chars")
        with self._connect(write=True) as conn:
            self._require_thread(conn, thread_id)
            if idempotency_key is not None:
                existing = conn.execute(
                    "SELECT * FROM messages WHERE thread_id=? AND idempotency_key=?", (thread_id, idempotency_key)).fetchone()
                if existing is not None:
                    same = (existing["sender"], existing["role"], existing["kind"], existing["recipient"],
                            existing["body"], _list_field(existing, "artifact_refs_json")) == (
                                sender, role, kind, recipient, body, refs)
                    if not same:
                        raise RelayError("idempotency_conflict", "Idempotency key reused with different payload")
                    return {**_message_dict(existing), "deduplicated": True}
            now = utc_now()
            seq = _scalar(conn, "SELECT COALESCE(MAX(seq), 0) + 1 FROM messages WHERE thread_id=?", (thread_id,))
            msg_id = _new_id("msg")
            _insert(conn, "messages", {
                "message_id": msg_id, "thread_id": thread_id, "seq": seq, "sender": sender, "role": role, "kind": kind,
                "recipient": recipient, "body": body, "artifact_refs_json": _dumps(refs), "idempotency_key": idempotency_key,
                "created_at": now})
            _update(conn, "threads", "thread_id", thread_id, {"updated_at": now})
            return {"message_id": msg_id, "thread_id": thread_id, "seq": seq, "sender": sender, "role": role,
                    "kind": kind, "recipient": recipient, "body": body, "artifact_refs": refs,
                    "idempotency_key": idempotency_key, "created_at": now, "deduplicated": False}

    def list_inbox(self, *, thread_id: str | None = None, recipient: str | None = None,
                   role: str | None = None, cursor: int = 0, limit: int = 50) -> dict[str, Any]:
        _require_int(cursor, "cursor", 0)
        _require_int(limit, "limit", 1)
        if role is not None and role not in MESSAGE_ROLES:
            raise RelayError("invalid_args", f"Invalid role {role!r}")
        if thread_id is not None:
            thread_id = self.validate_id(thread_id, "thread_id")
            where, params, order = "thread_id=? AND seq > ?", [thread_id, cursor], "seq ASC"
        else:
            where, params, order = "id > ?", [cursor], "id ASC"
        for col, val in (("recipient", recipient), ("role", role)):
            if val is not None:
                where += f" AND {col}=?"
                params.append(val)
        rows = self._fetch_all(f"SELECT * FROM messages WHERE {where} ORDER BY {order} LIMIT ?", tuple(params) + (limit + 1,))
        has_more = len(rows) > limit
        batch = rows[:limit]
        next_cursor = int(batch[-1]["seq"] if thread_id is not None else batch[-1]["id"]) if batch else cursor
        return {"messages": [_message_dict(row) for row in batch], "cursor": cursor, "next_cursor": next_cursor, "has_more": has_more}

    def request_decision(self, thread_id: str, *, question: str, requested_by: str,
                         options: list[str] | None = None, context_packet: str = "", diff_excerpt: str = "",
                         job_id: str | None = None, decision_id: str | None = None,
                         supersede_decision_ids: list[str] | None = None,
                         review_target: str | None = None,
                         scope_paths: list[str] | None = None) -> dict[str, Any]:
        thread_id = self.validate_id(thread_id, "thread_id")
        _require_text(question, "question")
        _require_text(requested_by, "requested_by")
        if not isinstance(context_packet, str) or len(context_packet.encode("utf-8")) > MAX_CONTEXT_PACKET_BYTES:
            raise RelayError("invalid_args", f"context_packet exceeds {MAX_CONTEXT_PACKET_BYTES} bytes")
        if not isinstance(diff_excerpt, str) or len(diff_excerpt.encode("utf-8")) > MAX_DIFF_EXCERPT_BYTES:
            raise RelayError("invalid_args", f"diff_excerpt exceeds {MAX_DIFF_EXCERPT_BYTES} bytes")
        job_id = _opt_job_id(job_id)
        opts = _string_list(options, "options")
        did = _opt_id(decision_id, "decision_id") or _new_id("dec")
        with self._connect(write=True) as conn:
            self._require_thread(conn, thread_id)
            superseded = hub_decisions.create_decision(
                conn, thread_id=thread_id, question=question, requested_by=requested_by, options=opts,
                context_packet=context_packet, diff_excerpt=diff_excerpt, job_id=job_id, decision_id=did,
                supersede_decision_ids=supersede_decision_ids,
                review_target=review_target, scope_paths=scope_paths)
        return {**self.get_decision(did), "superseded_decision_ids": superseded}

    def cancel_decision(self, decision_id: str, *, cancelled_by: str = "coordinator", reason: str = "",
                        next_state: str = "planning") -> dict[str, Any]:
        with self._connect(write=True) as conn:
            return hub_decisions.cancel_decision(
                conn, decision_id, cancelled_by=cancelled_by, reason=reason, next_state=next_state)

    def submit_decision(self, decision_id: str, *, decision: str, decided_by: str, rationale: str = "",
                        must_preserve: list[str] | None = None, next_state: str = "planning",
                        message_body: str | None = None, message_sender: str | None = None,
                        message_role: str = "reviewer", message_kind: str = "review",
                        artifact_refs: list[str] | None = None, idempotency_key: str | None = None,
                        cancel_decision_ids: list[str] | None = None,
                        pre_resolve_check: Callable[[sqlite3.Connection, sqlite3.Row], None] | None = None,
                        ) -> dict[str, Any]:
        with self._connect(write=True) as conn:
            return hub_decisions.submit_decision(
                conn, decision_id, decision=decision, decided_by=decided_by, rationale=rationale,
                must_preserve=must_preserve, next_state=next_state, message_body=message_body,
                message_sender=message_sender, message_role=message_role, message_kind=message_kind,
                artifact_refs=artifact_refs, idempotency_key=idempotency_key,
                cancel_decision_ids=cancel_decision_ids, pre_resolve_check=pre_resolve_check)

    def latest_resolved_decision(self, thread_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            return hub_decisions.latest_resolved_decision(conn, thread_id)

    def get_decision(self, decision_id: str) -> dict[str, Any]:
        decision_id = self.validate_id(decision_id, "decision_id")
        row = self._fetch_one("SELECT * FROM decisions WHERE decision_id=?", (decision_id,))
        if row is None:
            raise RelayError("decision_not_found", f"Decision {decision_id!r} not found")
        return _decision_dict(row)

    def list_decisions(self, *, thread_id: str | None = None, status: str | None = None,
                       limit: int = 50) -> list[dict[str, Any]]:
        _require_int(limit, "limit", 0)
        if status is not None and status not in DECISION_STATES:
            raise RelayError("invalid_args", f"Invalid status {status!r}")
        thread_id = _opt_id(thread_id, "thread_id")
        sql, params = _list_sql(
            "decisions", [("thread_id", thread_id), ("status", status)],
            "created_at DESC, decision_id DESC", limit)
        return [_decision_dict(row) for row in self._fetch_all(sql, tuple(params))]

    def record_external_review(self, *, job_id: str, verdict: str, reviewer: str, summary: str,
                               findings: list[str], blocking_findings: list[str], thread_id: str | None = None,
                               must_preserve: list[str] | None = None, body: str = "",
                               review_id: str | None = None, _conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        _validate_job_id(job_id)
        if verdict not in ("PASS", "CHANGES_REQUESTED"):
            raise RelayError("invalid_args", f"Invalid verdict {verdict!r}")
        _require_text(reviewer, "reviewer")
        if not isinstance(summary, str) or not isinstance(body, str):
            raise RelayError("invalid_args", "summary and body must be strings")
        find = _string_list(findings, "findings")
        blocking = _string_list(blocking_findings, "blocking_findings")
        preserve = _string_list(must_preserve, "must_preserve")
        thread_id = _opt_id(thread_id, "thread_id")
        rid = _opt_id(review_id, "review_id") or _new_id("rev")
        now = utc_now()
        with self._connect(write=True) if _conn is None else nullcontext(_conn) as conn:
            trow = self._require_thread(conn, thread_id) if thread_id is not None else None
            if trow is not None and trow["job_id"] not in (None, job_id):
                raise RelayError("invalid_args", f"Thread {thread_id!r} belongs to another job")
            if trow is not None:
                preserve = _merge_unique(_list_field(trow, "must_preserve_json"), preserve)
            existing = conn.execute("SELECT * FROM external_reviews WHERE review_id=?", (rid,)).fetchone()
            if existing is not None:
                same = (
                    existing["job_id"] == job_id
                    and existing["thread_id"] == thread_id
                    and existing["verdict"] == verdict
                    and existing["reviewer"] == reviewer
                    and existing["summary"] == summary
                    and existing["body"] == body
                    and _list_field(existing, "findings_json") == find
                    and _list_field(existing, "blocking_findings_json") == blocking
                    and _list_field(existing, "must_preserve_json") == preserve
                )
                if not same:
                    raise RelayError("review_exists", f"Review {rid!r} already exists")
                return _review_dict(existing)
            try:
                _insert(conn, "external_reviews", {
                    "review_id": rid, "thread_id": thread_id, "job_id": job_id, "verdict": verdict, "reviewer": reviewer,
                    "summary": summary, "findings_json": _dumps(find), "blocking_findings_json": _dumps(blocking),
                    "must_preserve_json": _dumps(preserve), "body": body, "created_at": now})
            except sqlite3.IntegrityError as exc:
                raise RelayError("review_exists", f"Review {rid!r} already exists") from exc
            if trow is not None:
                state = trow["state"]
                if verdict == "CHANGES_REQUESTED":
                    state = "needs_revision"
                elif state not in ("approved", "closed"):
                    state = "waiting_approval"
                _update(conn, "threads", "thread_id", str(thread_id),
                        {"state": state, "must_preserve_json": _dumps(preserve), "updated_at": now})
            row = conn.execute("SELECT * FROM external_reviews WHERE review_id=?", (rid,)).fetchone()
        return _review_dict(row)

    def list_external_reviews(self, *, job_id: str | None = None, thread_id: str | None = None,
                              limit: int = 50) -> list[dict[str, Any]]:
        _require_int(limit, "limit", 0)
        job_id = _opt_job_id(job_id)
        thread_id = _opt_id(thread_id, "thread_id")
        sql, params = _list_sql(
            "external_reviews", [("job_id", job_id), ("thread_id", thread_id)],
            "created_at DESC, review_id DESC", limit)
        return [_review_dict(row) for row in self._fetch_all(sql, tuple(params))]

    def request_approval(self, *, action: str, summary: str, requested_by: str = "remote",
                         thread_id: str | None = None, job_id: str | None = None,
                         payload: dict[str, Any] | None = None, approval_id: str | None = None) -> dict[str, Any]:
        _require_text(action, "action")
        _require_text(summary, "summary")
        _require_text(requested_by, "requested_by")
        thread_id = _opt_id(thread_id, "thread_id")
        job_id = _opt_job_id(job_id)
        if payload is not None and not isinstance(payload, dict):
            raise RelayError("invalid_args", "payload must be a dict")
        aid = _opt_id(approval_id, "approval_id") or _new_id("apr")
        now = utc_now()
        with self._connect(write=True) as conn:
            if thread_id is not None:
                self._require_thread(conn, thread_id)
            try:
                _insert(conn, "approvals", {
                    "approval_id": aid, "thread_id": thread_id, "job_id": job_id, "action": action, "status": "pending",
                    "requested_by": requested_by, "summary": summary, "payload_json": _dumps(payload or {}),
                    "decision_note": None, "decided_by": None, "created_at": now, "decided_at": None})
            except sqlite3.IntegrityError as exc:
                raise RelayError("approval_exists", f"Approval {aid!r} already exists") from exc
            if thread_id is not None:
                _update(conn, "threads", "thread_id", thread_id, {"state": "waiting_approval", "updated_at": now})
        return self.get_approval(aid)

    def decide_approval(self, approval_id: str, *, approve: bool, decided_by: str = "local_user",
                        note: str = "") -> dict[str, Any]:
        approval_id = self.validate_id(approval_id, "approval_id")
        _require_text(decided_by, "decided_by")
        if not isinstance(note, str):
            raise RelayError("invalid_args", "note must be a string")
        now = utc_now()
        with self._connect(write=True) as conn:
            row = conn.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
            if row is None:
                raise RelayError("approval_not_found", f"Approval {approval_id!r} not found")
            if row["status"] != "pending":
                raise RelayError("approval_not_pending", f"Approval {approval_id!r} is {row['status']}")
            _update(conn, "approvals", "approval_id", approval_id,
                    {"status": "approved" if approve else "rejected", "decision_note": note,
                     "decided_by": decided_by, "decided_at": now})
            thread_id = row["thread_id"]
            if thread_id is not None:
                trow = conn.execute("SELECT * FROM threads WHERE thread_id=?", (thread_id,)).fetchone()
                if trow is not None and trow["state"] == "waiting_approval":
                    remaining = _scalar(
                        conn, "SELECT COUNT(*) FROM approvals WHERE thread_id=? AND status='pending'", (thread_id,))
                    if not approve or remaining == 0:
                        _update(conn, "threads", "thread_id", thread_id,
                                {"state": "approved" if approve else "needs_revision", "updated_at": now})
        return self.get_approval(approval_id)

    def get_approval(self, approval_id: str) -> dict[str, Any]:
        approval_id = self.validate_id(approval_id, "approval_id")
        row = self._fetch_one("SELECT * FROM approvals WHERE approval_id=?", (approval_id,))
        if row is None:
            raise RelayError("approval_not_found", f"Approval {approval_id!r} not found")
        return _approval_dict(row)

    def list_approvals(self, *, thread_id: str | None = None, job_id: str | None = None,
                       status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        _require_int(limit, "limit", 0)
        if status is not None and status not in APPROVAL_STATES:
            raise RelayError("invalid_args", f"Invalid status {status!r}")
        thread_id = _opt_id(thread_id, "thread_id")
        job_id = _opt_job_id(job_id)
        sql, params = _list_sql(
            "approvals", [("thread_id", thread_id), ("job_id", job_id), ("status", status)],
            "created_at DESC, approval_id DESC", limit)
        return [_approval_dict(row) for row in self._fetch_all(sql, tuple(params))]

    def reserve_files(self, thread_id: str, *, agent: str, paths: list[str], reason: str = "",
                      ttl_seconds: int = 1800) -> dict[str, Any]:
        thread_id = self.validate_id(thread_id, "thread_id")
        _require_text(agent, "agent")
        if not isinstance(reason, str):
            raise RelayError("invalid_args", "reason must be a string")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= 86400:
            raise RelayError("invalid_args", "ttl_seconds must be an integer in 1..86400")
        if not isinstance(paths, list) or not paths:
            raise RelayError("invalid_args", "paths must be a non-empty list")
        norm_paths = list(dict.fromkeys(_normalize_path(raw) for raw in paths))
        rid = _new_id("res")
        now = utc_now()
        expires_at = _iso_after(ttl_seconds)
        with self._connect(write=True) as conn:
            self._require_thread(conn, thread_id)
            other_rows = conn.execute(
                "SELECT * FROM reservations WHERE agent<>? AND released_at IS NULL AND expires_at > ?", (agent, now)).fetchall()
            conflicts: list[dict[str, Any]] = []
            for other in other_rows:
                other_paths = _list_field(other, "paths_json")
                overlap = sorted({p for p in norm_paths for q in other_paths if _paths_overlap(p, q)})
                if overlap:
                    conflicts.append({"reservation_id": other["reservation_id"], "thread_id": other["thread_id"],
                                      "agent": other["agent"], "paths": overlap, "expires_at": other["expires_at"]})
            _insert(conn, "reservations", {
                "reservation_id": rid, "thread_id": thread_id, "agent": agent, "paths_json": _dumps(norm_paths),
                "reason": reason, "expires_at": expires_at, "released_at": None, "created_at": now})
            row = conn.execute("SELECT * FROM reservations WHERE reservation_id=?", (rid,)).fetchone()
        return {**_reservation_dict(row), "conflicts": conflicts}

    def release_reservation(self, reservation_id: str) -> dict[str, Any]:
        reservation_id = self.validate_id(reservation_id, "reservation_id")
        now = utc_now()
        with self._connect(write=True) as conn:
            row = conn.execute("SELECT * FROM reservations WHERE reservation_id=?", (reservation_id,)).fetchone()
            if row is None:
                raise RelayError("reservation_not_found", f"Reservation {reservation_id!r} not found")
            if row["released_at"] is None:
                _update(conn, "reservations", "reservation_id", reservation_id, {"released_at": now})
                row = conn.execute("SELECT * FROM reservations WHERE reservation_id=?", (reservation_id,)).fetchone()
        return _reservation_dict(row)

    def list_reservations(self, *, thread_id: str | None = None, active_only: bool = True) -> list[dict[str, Any]]:
        thread_id = _opt_id(thread_id, "thread_id")
        clauses = ["thread_id=?"] if thread_id is not None else []
        params: list[Any] = [thread_id] if thread_id is not None else []
        if active_only:
            clauses.extend(["released_at IS NULL", "expires_at > ?"])
            params.append(utc_now())
        sql = "SELECT * FROM reservations" + _where(clauses) + " ORDER BY created_at DESC, reservation_id DESC"
        return [_reservation_dict(row) for row in self._fetch_all(sql, tuple(params))]

    def summary(self) -> dict[str, Any]:
        with self._connect() as conn:
            by_state = {row["state"]: int(row["n"]) for row in conn.execute(
                "SELECT state, COUNT(*) AS n FROM threads GROUP BY state").fetchall()}
            return {
                "db_path": str(self.db_path), "threads_total": _scalar(conn, "SELECT COUNT(*) FROM threads"),
                "threads_by_state": by_state,
                "pending_decisions": _scalar(conn, "SELECT COUNT(*) FROM decisions WHERE status='pending'"),
                "pending_approvals": _scalar(conn, "SELECT COUNT(*) FROM approvals WHERE status='pending'"),
                "external_reviews": _scalar(conn, "SELECT COUNT(*) FROM external_reviews"), "active_reservations": _scalar(conn, "SELECT COUNT(*) FROM reservations WHERE released_at IS NULL AND expires_at > ?", (utc_now(),))}
