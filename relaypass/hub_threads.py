"""Local SQLite WAL store for multi-agent collaboration state (threads, mailbox, decisions, reviews)."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import sqlite3
import stat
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
    out = _row_dict(row, {"must_preserve_json": "must_preserve", "metadata_json": "metadata"})
    out["archived"] = bool(out["archived"])
    return out


def _message_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = _row_dict(row, {"artifact_refs_json": "artifact_refs"})
    out.pop("id", None)
    return out


def _decision_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = _row_dict(row, {"options_json": "options", "must_preserve_json": "must_preserve"})
    raw_scope = _loads(out.pop("scope_paths_json", "[]"))
    out["scope_paths"] = raw_scope if isinstance(raw_scope, list) else []
    out.setdefault("review_target", None)
    out.pop("idempotency_payload_json", None)
    return out


def _review_dict(row: sqlite3.Row) -> dict[str, Any]:
    return _row_dict(row, {"findings_json": "findings", "blocking_findings_json": "blocking_findings", "must_preserve_json": "must_preserve"})


def _approval_dict(row: sqlite3.Row) -> dict[str, Any]:
    return _row_dict(row, {"payload_json": "payload"})


def _reservation_dict(row: sqlite3.Row) -> dict[str, Any]:
    return _row_dict(row, {"paths_json": "paths"})


def _canonical(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return os.path.normcase(str(Path(value).expanduser().resolve()))
    except (RuntimeError, ValueError, OSError):
        return None


class ThreadStore:
    """Collaboration hub backed by a local SQLite WAL database at `<state_dir>/hub.db`."""

    def __init__(self, state_dir: Path):
        self.state_path = Path(state_dir).absolute()
        self.root = self.state_path.resolve()
        self.db_path = self.root / "hub.db"
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        self.root.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                info = self.db_path.with_name("hub.db" + suffix).lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1 or getattr(info, "st_file_attributes", 0) & 0x400:
                raise RelayError("unsafe_path", "Linked or irregular Hub database file")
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
            columns = {row[1] for row in conn.execute("PRAGMA table_info(threads)")}
            if "archived" not in columns:
                conn.execute("ALTER TABLE threads ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            if "archived_at" not in columns:
                conn.execute("ALTER TABLE threads ADD COLUMN archived_at TEXT")
            self._extra_schema(conn)

    def _extra_schema(self, conn: sqlite3.Connection) -> None:
        """Initialize additional Hub tables within the same migration transaction."""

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
                out["artifacts_count"] = _scalar(conn, "SELECT COUNT(*) FROM artifacts WHERE thread_id=?", (thread_id,))
                out.update(messages_count=counts["mc"], pending_decisions=counts["pd"], pending_approvals=counts["pa"],
                           external_reviews=counts["er"], active_reservations=counts["ar"])
            return out

    def list_threads(self, *, state: str | None = None, job_id: str | None = None,
                     cwd: str | None = None, limit: int = 50, query: str | None = None,
                     include_archived: bool = False, include_counts: bool = False) -> list[dict[str, Any]]:
        _require_int(limit, "limit", 0)
        if type(include_archived) is not bool:
            raise RelayError("invalid_args", "expected boolean include_archived")
        clauses = [] if include_archived else ["t.archived=0"]
        params: list[Any] = []
        if state is not None:
            clauses.append("t.state=?")
            params.append(_validate_state(state))
        if job_id is not None:
            clauses.append("t.job_id=?")
            params.append(_validate_job_id(job_id))
        if cwd is not None:
            target = _canonical(_require_text(cwd, "cwd"))
            if not target:
                raise RelayError("invalid_args", "invalid working directory")
            clauses.append("canonical(t.cwd)=?")
            params.append(target)
        if query is not None and query != "":
            term = _require_text(query, "query").casefold()
            if len(term) > 4096 or chr(0) in term:
                raise RelayError("invalid_args", "invalid search term")
            pattern = "%" + term.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
            terms = [f"fold(t.{field}) LIKE ? ESCAPE '!'" for field in ("title", "goal", "thread_id", "cwd")]
            terms.append("EXISTS (SELECT 1 FROM messages m WHERE m.thread_id=t.thread_id AND fold(m.body) LIKE ? ESCAPE '!')")
            clauses.append("(" + " OR ".join(terms) + ")")
            params.extend([pattern] * len(terms))
        counts = """,
            (SELECT count(*) FROM messages WHERE thread_id=t.thread_id) AS messages_count,
            (SELECT count(*) FROM artifacts WHERE thread_id=t.thread_id) AS artifacts_count,
            (SELECT count(*) FROM decisions WHERE thread_id=t.thread_id AND status='pending') AS pending_decisions,
            (SELECT count(*) FROM approvals WHERE thread_id=t.thread_id AND status='pending') AS pending_approvals
            """ if include_counts else ""
        sql = "SELECT t.*" + counts + " FROM threads t" + _where(clauses) + " ORDER BY t.updated_at DESC, t.rowid DESC LIMIT ?"
        with self._connect() as conn:
            conn.create_function("fold", 1, lambda v: (v or "").casefold())
            conn.create_function("canonical", 1, _canonical)
            return [_thread_dict(row) for row in conn.execute(sql, (*params, limit))]

    def update_thread(self, thread_id: str, *, state: str | None = None, archived: bool | None = None,
                      title: str | None = None, goal: str | None = None, actor: str = "coordinator") -> dict[str, Any]:
        self.validate_id(thread_id, "thread_id")
        _require_text(actor, "actor")
        values: dict[str, Any] = {}
        if state is not None:
            values["state"] = _validate_state(state)
        if title is not None:
            values["title"] = _require_text(title, "title")
        if goal is not None:
            if not isinstance(goal, str):
                raise RelayError("invalid_args", "goal must be a string")
            values["goal"] = goal
        if archived is not None:
            if type(archived) is not bool:
                raise RelayError("invalid_args", "archived must be boolean")
            values["archived"] = int(archived)
        if not values:
            raise RelayError("invalid_args", "no changes specified")
        with self._connect(write=True) as conn:
            row = self._require_thread(conn, thread_id)
            now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            if archived is not None:
                values["archived_at"] = (row["archived_at"] or now) if archived else None
            values["updated_at"] = now
            _update(conn, "threads", "thread_id", thread_id, values)
        return self.get_thread(thread_id)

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

    def prune_threads(
        self,
        *,
        older_than_days: int = 7,
        cwd: str | None = None,
        close: bool = True,
        dry_run: bool = False,
        actor: str = "coordinator",
        exclude_job_ids: set[str] | frozenset[str] | None = None,
    ) -> dict[str, Any]:
        """Soft-archive stale threads with no pending tickets or active linked jobs."""
        days = _require_int(older_than_days, "older_than_days", 1)
        if days > 3650:
            raise RelayError("invalid_args", "older_than_days must be <= 3650")
        if type(close) is not bool or type(dry_run) is not bool:
            raise RelayError("invalid_args", "close and dry_run must be booleans")
        _require_text(actor, "actor")
        clauses = [
            "t.archived=0",
            "t.state NOT IN ('waiting_decision', 'waiting_approval')",
            "NOT EXISTS (SELECT 1 FROM decisions d WHERE d.thread_id=t.thread_id AND d.status='pending')",
            "NOT EXISTS (SELECT 1 FROM approvals a WHERE a.thread_id=t.thread_id AND a.status='pending')",
        ]
        params: list[Any] = []
        if cwd is not None:
            target = _canonical(_require_text(cwd, "cwd"))
            if not target:
                raise RelayError("invalid_args", "invalid working directory")
            clauses.append("canonical(t.cwd)=?")
            params.append(target)
        now_dt = datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(days=days)
        now_iso = now_dt.isoformat(timespec="microseconds")
        excluded = set(exclude_job_ids or ())
        sql = "SELECT t.* FROM threads t" + _where(clauses) + " ORDER BY t.updated_at ASC, t.rowid ASC"
        matched: list[dict[str, Any]] = []
        with self._connect(write=not dry_run) as conn:
            conn.create_function("canonical", 1, _canonical)
            for row in conn.execute(sql, tuple(params)).fetchall():
                if row["job_id"] and row["job_id"] in excluded:
                    continue
                updated_dt = _parse_utc(row["updated_at"])
                if updated_dt is None or updated_dt > cutoff:
                    continue
                matched.append({
                    "thread_id": row["thread_id"],
                    "title": row["title"],
                    "state": "closed" if (close and not dry_run) else row["state"],
                    "cwd": row["cwd"],
                    "updated_at": row["updated_at"],
                })
                if not dry_run:
                    values: dict[str, Any] = {
                        "archived": 1,
                        "archived_at": row["archived_at"] or now_iso,
                        "updated_at": now_iso,
                    }
                    if close:
                        values["state"] = "closed"
                    _update(conn, "threads", "thread_id", row["thread_id"], values)
        return {
            "ok": True,
            "dry_run": dry_run,
            "older_than_days": days,
            "close": close,
            "cutoff": cutoff.isoformat(),
            "count": len(matched),
            "threads": matched,
        }


def _parse_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)

