"""Local SQLite WAL store for multi-agent collaboration state (threads, mailbox, decisions, reviews)."""

from __future__ import annotations

import contextlib
import json
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .core import RelayError, utc_now
from .store import JOB_ID_RE

COLLAB_STATES = frozenset(
    {"open", "planning", "needs_context", "waiting_decision", "waiting_approval", "needs_revision", "approved", "closed"}
)
DECISION_STATES = frozenset({"pending", "resolved", "cancelled"})
APPROVAL_STATES = frozenset({"pending", "approved", "rejected", "expired"})
MESSAGE_ROLES = frozenset({"architect", "implementer", "reviewer", "coordinator", "human"})
MESSAGE_KINDS = frozenset({"message", "handoff", "status", "decision", "review", "approval", "system"})
MAX_MESSAGE_BYTES = 65_536
MAX_CONTEXT_PACKET_BYTES = 51_200
MAX_DIFF_EXCERPT_BYTES = 32_768
HUB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS threads (thread_id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL, cwd TEXT, state TEXT NOT NULL, job_id TEXT, created_by TEXT NOT NULL, must_preserve_json TEXT NOT NULL, metadata_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT UNIQUE NOT NULL, thread_id TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE, seq INTEGER NOT NULL, sender TEXT NOT NULL, role TEXT NOT NULL, kind TEXT NOT NULL, recipient TEXT, body TEXT NOT NULL, artifact_refs_json TEXT NOT NULL, idempotency_key TEXT, created_at TEXT NOT NULL, UNIQUE(thread_id, seq), UNIQUE(thread_id, idempotency_key))",
    "CREATE TABLE IF NOT EXISTS decisions (decision_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE, job_id TEXT, status TEXT NOT NULL, question TEXT NOT NULL, options_json TEXT NOT NULL, context_packet TEXT NOT NULL, diff_excerpt TEXT NOT NULL, requested_by TEXT NOT NULL, decision TEXT, rationale TEXT, must_preserve_json TEXT NOT NULL, decided_by TEXT, created_at TEXT NOT NULL, resolved_at TEXT)",
    "CREATE TABLE IF NOT EXISTS external_reviews (review_id TEXT PRIMARY KEY, thread_id TEXT REFERENCES threads(thread_id) ON DELETE SET NULL, job_id TEXT NOT NULL, verdict TEXT NOT NULL, reviewer TEXT NOT NULL, summary TEXT NOT NULL, findings_json TEXT NOT NULL, blocking_findings_json TEXT NOT NULL, must_preserve_json TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS approvals (approval_id TEXT PRIMARY KEY, thread_id TEXT REFERENCES threads(thread_id) ON DELETE SET NULL, job_id TEXT, action TEXT NOT NULL, status TEXT NOT NULL, requested_by TEXT NOT NULL, summary TEXT NOT NULL, payload_json TEXT NOT NULL, decision_note TEXT, decided_by TEXT, created_at TEXT NOT NULL, decided_at TEXT)",
    "CREATE TABLE IF NOT EXISTS reservations (reservation_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE, agent TEXT NOT NULL, paths_json TEXT NOT NULL, reason TEXT NOT NULL, expires_at TEXT NOT NULL, released_at TEXT, created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_threads_state ON threads(state)",
    "CREATE INDEX IF NOT EXISTS idx_threads_job_id ON threads(job_id)",
    "CREATE INDEX IF NOT EXISTS idx_messages_thread_seq ON messages(thread_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_decisions_thread_status ON decisions(thread_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_external_reviews_job_id ON external_reviews(job_id)",
    "CREATE INDEX IF NOT EXISTS idx_approvals_status_thread ON approvals(status, thread_id)",
)

_THREAD_COUNTS_SQL = "SELECT (SELECT COUNT(*) FROM messages WHERE thread_id=?) AS mc, (SELECT COUNT(*) FROM decisions WHERE thread_id=? AND status='pending') AS pd, (SELECT COUNT(*) FROM approvals WHERE thread_id=? AND status='pending') AS pa, (SELECT COUNT(*) FROM external_reviews WHERE thread_id=?) AS er, (SELECT COUNT(*) FROM reservations WHERE thread_id=? AND released_at IS NULL AND expires_at > ?) AS ar"


def _new_id(prefix: str) -> str:
    stamp = utc_now().replace("-", "").replace(":", "").split("+", 1)[0]
    return f"{prefix}-{stamp}-{secrets.token_hex(6)}"


def _iso_after(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(raw: Any) -> Any:
    return json.loads(raw) if isinstance(raw, str) else raw


def _list_field(row: sqlite3.Row, column: str) -> list[Any]:
    value = _loads(row[column])
    return value if isinstance(value, list) else []


def _require_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RelayError("invalid_args", f"{label} must be a non-empty string")
    return value


def _require_int(value: Any, label: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise RelayError("invalid_args", f"{label} must be an integer >= {minimum}")
    return value


def _string_list(value: Any, label: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise RelayError("invalid_args", f"{label} must be a list of strings")
    return list(value)


def _merge_unique(existing: list[Any], new: list[str]) -> list[Any]:
    return list(dict.fromkeys([*existing, *new]))


def _validate_state(state: str, label: str = "state") -> str:
    if state not in COLLAB_STATES:
        raise RelayError("invalid_args", f"Invalid {label} {state!r}")
    return state


def _validate_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
        raise RelayError("invalid_args", f"Invalid job_id {job_id!r}")
    return job_id


def _validate_id(raw: str, label: str = "id") -> str:
    if not isinstance(raw, str) or not HUB_ID_RE.fullmatch(raw) or raw in (".", "..") or ".." in raw:
        raise RelayError("invalid_args", f"Invalid {label} {raw!r}")
    return raw


def _opt_id(raw: str | None, label: str) -> str | None:
    return _validate_id(raw, label) if raw is not None else None


def _opt_job_id(job_id: str | None) -> str | None:
    return _validate_job_id(job_id) if job_id is not None else None


def _insert(conn: sqlite3.Connection, table: str, values: dict[str, Any]) -> None:
    cols = ", ".join(values)
    marks = ",".join("?" for _ in values)
    conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(values.values()))


def _update(conn: sqlite3.Connection, table: str, key_col: str, key: str, values: dict[str, Any]) -> None:
    sets = ", ".join(f"{col}=?" for col in values)
    conn.execute(f"UPDATE {table} SET {sets} WHERE {key_col}=?", (*values.values(), key))


def _where(clauses: list[str]) -> str:
    return " WHERE " + " AND ".join(clauses) if clauses else ""


def _list_sql(table: str, filters: list[tuple[str, Any]], order: str, limit: int) -> tuple[str, list[Any]]:
    active = [(col, value) for col, value in filters if value is not None]
    sql = f"SELECT * FROM {table}{_where([f'{col}=?' for col, _ in active])} ORDER BY {order} LIMIT ?"
    return sql, [value for _, value in active] + [limit]


def _scalar(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> int:
    row = conn.execute(sql, params).fetchone()
    return int(row[0]) if row is not None else 0


def _normalize_path(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise RelayError("invalid_args", "Reservation paths must be non-empty strings")
    text = raw.strip().replace("\\", "/")
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise RelayError("invalid_args", f"Invalid reservation path {raw!r}")
    return ("/" if text.startswith("/") else "") + "/".join(parts)


def _paths_overlap(left: str, right: str) -> bool:
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def _row_dict(row: sqlite3.Row, fields: dict[str, str]) -> dict[str, Any]:
    out = dict(row)
    for source, target in fields.items():
        out[target] = _loads(out.pop(source))
    return out


def _thread_dict(row: sqlite3.Row) -> dict[str, Any]:
    return _row_dict(row, {"must_preserve_json": "must_preserve", "metadata_json": "metadata"})


def _message_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = _row_dict(row, {"artifact_refs_json": "artifact_refs"})
    out.pop("id", None)
    return out


def _decision_dict(row: sqlite3.Row) -> dict[str, Any]:
    return _row_dict(row, {"options_json": "options", "must_preserve_json": "must_preserve"})


def _review_dict(row: sqlite3.Row) -> dict[str, Any]:
    return _row_dict(row, {"findings_json": "findings", "blocking_findings_json": "blocking_findings", "must_preserve_json": "must_preserve"})


def _approval_dict(row: sqlite3.Row) -> dict[str, Any]:
    return _row_dict(row, {"payload_json": "payload"})


def _reservation_dict(row: sqlite3.Row) -> dict[str, Any]:
    return _row_dict(row, {"paths_json": "paths"})


class HubStore:
    """Collaboration hub backed by a local SQLite WAL database at `<state_dir>/hub.db`."""

    def __init__(self, state_dir: Path):
        self.root = Path(state_dir).resolve()
        self.db_path = self.root / "hub.db"
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        self.root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        pragmas = ("PRAGMA busy_timeout=5000", "PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL", "PRAGMA foreign_keys=ON")
        try:
            for pragma in pragmas:
                conn.execute(pragma)
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect(write=True) as conn:
            for statement in _SCHEMA:
                conn.execute(statement)

    def _thread_row(self, conn: sqlite3.Connection, thread_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM threads WHERE thread_id=?", (thread_id,)).fetchone()

    def _require_thread(self, conn: sqlite3.Connection, thread_id: str) -> sqlite3.Row:
        row = self._thread_row(conn, thread_id)
        if row is None:
            raise RelayError("thread_not_found", f"Thread {thread_id!r} not found")
        return row

    def _fetch_one(self, sql: str, params: tuple[Any, ...]) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(sql, params).fetchone()

    def _fetch_all(self, sql: str, params: tuple[Any, ...]) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(sql, params).fetchall()

    def validate_id(self, raw: str, label: str = "id") -> str:
        return _validate_id(raw, label)

    def create_thread(self, *, title: str, goal: str = "", cwd: str | None = None, job_id: str | None = None,
                      created_by: str = "coordinator", state: str = "open", must_preserve: list[str] | None = None,
                      thread_id: str | None = None, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        _require_text(title, "title")
        _require_text(created_by, "created_by")
        _validate_state(state)
        job_id = _opt_job_id(job_id)
        if not isinstance(goal, str):
            raise RelayError("invalid_args", "goal must be a string")
        if metadata is not None and not isinstance(metadata, dict):
            raise RelayError("invalid_args", "metadata must be a dict")
        tid = _opt_id(thread_id, "thread_id") or _new_id("thr")
        preserve = _merge_unique([], _string_list(must_preserve, "must_preserve"))
        now = utc_now()
        with self._connect(write=True) as conn:
            if self._thread_row(conn, tid) is not None:
                raise RelayError("thread_exists", f"Thread {tid!r} already exists")
            try:
                _insert(conn, "threads", {
                    "thread_id": tid, "title": title, "goal": goal, "cwd": str(cwd) if cwd is not None else None,
                    "state": state, "job_id": job_id, "created_by": created_by, "must_preserve_json": _dumps(preserve),
                    "metadata_json": _dumps(metadata or {}), "created_at": now, "updated_at": now})
            except sqlite3.IntegrityError as exc:
                raise RelayError("thread_exists", f"Thread {tid!r} already exists") from exc
        return self.get_thread(tid, include_details=False)

    def get_thread(self, thread_id: str, *, include_details: bool = True) -> dict[str, Any]:
        thread_id = self.validate_id(thread_id, "thread_id")
        with self._connect() as conn:
            out = _thread_dict(self._require_thread(conn, thread_id))
            if include_details:
                counts = conn.execute(_THREAD_COUNTS_SQL, (thread_id,) * 5 + (utc_now(),)).fetchone()
                out.update(messages_count=counts["mc"], pending_decisions=counts["pd"], pending_approvals=counts["pa"],
                           external_reviews=counts["er"], active_reservations=counts["ar"])
            return out

    def list_threads(self, *, state: str | None = None, job_id: str | None = None,
                     cwd: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if state is not None:
            _validate_state(state)
        job_id = _opt_job_id(job_id)
        _require_int(limit, "limit", 0)
        sql, params = _list_sql(
            "threads", [("state", state), ("job_id", job_id), ("cwd", cwd)], "updated_at DESC, rowid DESC", limit)
        return [_thread_dict(row) for row in self._fetch_all(sql, tuple(params))]

    def update_thread_state(self, thread_id: str, state: str, *, job_id: str | None = None,
                            must_preserve: list[str] | None = None) -> dict[str, Any]:
        thread_id = self.validate_id(thread_id, "thread_id")
        _validate_state(state)
        job_id = _opt_job_id(job_id)
        new_preserve = _string_list(must_preserve, "must_preserve")
        with self._connect(write=True) as conn:
            row = self._require_thread(conn, thread_id)
            merged = _merge_unique(_list_field(row, "must_preserve_json"), new_preserve)
            _update(conn, "threads", "thread_id", thread_id,
                    {"state": state, "job_id": job_id if job_id is not None else row["job_id"],
                     "must_preserve_json": _dumps(merged), "updated_at": utc_now()})
        return self.get_thread(thread_id, include_details=False)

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
                         job_id: str | None = None, decision_id: str | None = None) -> dict[str, Any]:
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
        now = utc_now()
        with self._connect(write=True) as conn:
            self._require_thread(conn, thread_id)
            try:
                _insert(conn, "decisions", {
                    "decision_id": did, "thread_id": thread_id, "job_id": job_id, "status": "pending", "question": question,
                    "options_json": _dumps(opts), "context_packet": context_packet, "diff_excerpt": diff_excerpt, "decision": None,
                    "requested_by": requested_by, "rationale": None, "must_preserve_json": _dumps([]), "decided_by": None,
                    "created_at": now, "resolved_at": None})
            except sqlite3.IntegrityError as exc:
                raise RelayError("decision_exists", f"Decision {did!r} already exists") from exc
            _update(conn, "threads", "thread_id", thread_id, {"state": "waiting_decision", "updated_at": now})
        return self.get_decision(did)

    def submit_decision(self, decision_id: str, *, decision: str, decided_by: str, rationale: str = "",
                        must_preserve: list[str] | None = None, next_state: str = "planning") -> dict[str, Any]:
        decision_id = self.validate_id(decision_id, "decision_id")
        _require_text(decision, "decision")
        _require_text(decided_by, "decided_by")
        _validate_state(next_state, "next_state")
        new_preserve = _string_list(must_preserve, "must_preserve")
        now = utc_now()
        with self._connect(write=True) as conn:
            row = conn.execute("SELECT * FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()
            if row is None:
                raise RelayError("decision_not_found", f"Decision {decision_id!r} not found")
            if row["status"] != "pending":
                raise RelayError("decision_not_pending", f"Decision {decision_id!r} is {row['status']}")
            merged_dec = _merge_unique(_list_field(row, "must_preserve_json"), new_preserve)
            _update(conn, "decisions", "decision_id", decision_id,
                    {"status": "resolved", "decision": decision, "rationale": rationale,
                     "must_preserve_json": _dumps(merged_dec), "decided_by": decided_by, "resolved_at": now})
            thread_id = row["thread_id"]
            trow = conn.execute("SELECT * FROM threads WHERE thread_id=?", (thread_id,)).fetchone()
            if trow is not None:
                merged_thread = _merge_unique(_list_field(trow, "must_preserve_json"), new_preserve)
                new_state = trow["state"]
                if new_state == "waiting_decision":
                    remaining = _scalar(conn, "SELECT COUNT(*) FROM decisions WHERE thread_id=? AND status='pending'", (thread_id,))
                    if remaining == 0:
                        new_state = next_state
                _update(conn, "threads", "thread_id", thread_id,
                        {"state": new_state, "must_preserve_json": _dumps(merged_thread), "updated_at": now})
        return self.get_decision(decision_id)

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
                               review_id: str | None = None) -> dict[str, Any]:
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
        with self._connect(write=True) as conn:
            trow = self._require_thread(conn, thread_id) if thread_id is not None else None
            if trow is not None:
                preserve = _merge_unique(_list_field(trow, "must_preserve_json"), preserve)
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
