"""Immutable verified Hub blobs. Multipart staging and receipts share the Hub write transaction."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
from pathlib import Path
from typing import Any

from .core import RelayError, utc_now
from .hub_threads import ThreadStore, _dumps, _insert, _new_id, _require_int

PART_LIMIT = 512 * 1024
BLOB_LIMIT = 4 * PART_LIMIT
KINDS = ("patch", "file", "bundle", "report", "other")

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS artifacts (
        artifact_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads ON DELETE CASCADE,
        name TEXT NOT NULL, kind TEXT NOT NULL, encoding TEXT NOT NULL, mime_type TEXT NOT NULL,
        size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, created_by TEXT NOT NULL, summary TEXT NOT NULL,
        storage_relpath TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, metadata_json TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS artifacts_by_thread ON artifacts(thread_id, created_at)",
    """CREATE TABLE IF NOT EXISTS artifact_uploads (
        thread_id TEXT NOT NULL REFERENCES threads ON DELETE CASCADE, upload_key TEXT NOT NULL,
        spec TEXT NOT NULL, hashes TEXT NOT NULL, staging BLOB, artifact_id TEXT REFERENCES artifacts,
        PRIMARY KEY(thread_id, upload_key))""",
    "CREATE TABLE IF NOT EXISTS hub_revision(id INTEGER PRIMARY KEY, revision INTEGER NOT NULL)",
    "INSERT OR IGNORE INTO hub_revision VALUES (1,0)",
)


def _invalid() -> RelayError:
    return RelayError("invalid_args", "Invalid artifact parameters")


def _corrupt() -> RelayError:
    return RelayError("artifact_corrupt", "Artifact storage or integrity check failed")


def _reserved(part: str) -> bool:
    # Apply Windows device-name restrictions consistently on every host.
    stem = part.partition(".")[0].rstrip().upper()
    return bool(re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", stem))


def _safe_label(value: str) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 255 and value.isprintable()
            and ".." not in value and not re.search(r'[\\:*?"<>|]', value)
            and all(s and s == s.strip() and not s.endswith(".") and not _reserved(s)
                    for s in value.split("/")))


def _decode(content: str, encoding: str) -> bytes:
    if not isinstance(content, str) or encoding not in ("utf-8", "base64"):
        raise _invalid()
    if len(content) > 4 * ((PART_LIMIT + 2) // 3):
        raise _invalid()
    try:
        part = content.encode() if encoding == "utf-8" else base64.b64decode(content, validate=True)
    except ValueError:
        raise _invalid() from None
    if len(part) > PART_LIMIT:
        raise RelayError("artifact_too_large", "Chunk exceeds 512 KiB")
    return part


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _unlinked(path: Path) -> None:
    for p in (*reversed(path.parents), path):
        try:
            info = p.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise _corrupt()


def _read(path: Path, size: int, digest: str) -> bytes:
    _unlinked(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 <= size == info.st_size <= BLOB_LIMIT:
        raise _corrupt()
    with path.open("rb") as src:
        if not os.path.samestat(info, os.fstat(src.fileno())):
            raise _corrupt()
        data = src.read(BLOB_LIMIT + 1)
    if len(data) != size or _hash(data) != digest:
        raise _corrupt()
    return data


def write_verified(path: Path, data: bytes, digest: str) -> None:
    """Atomically replace a regular output file, never follow links or trust the supplied label."""
    try:
        path = path.absolute()
        _unlinked(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _unlinked(path)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            tmp = Path(out.name)
            try:
                out.write(data)
                out.close()
                _read(tmp, len(data), digest)
                _unlinked(path)
                tmp.replace(path)
            finally:
                out.close()
                tmp.unlink(missing_ok=True)
    except OSError:
        raise _corrupt() from None


def _metadata(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result.pop("storage_relpath")
    result["metadata"] = json.loads(result.pop("metadata_json"))
    return result


def _receipt(conn: sqlite3.Connection, artifact_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()
    if not row:
        raise RelayError("artifact_not_found", "Artifact not found")
    return {**_metadata(row), "complete": True}


def _stage(conn: sqlite3.Connection, tid: str, key: str, spec: str, part: bytes, index: int,
           count: int) -> bytes | dict[str, Any]:
    row = conn.execute("SELECT * FROM artifact_uploads WHERE thread_id=? AND upload_key=?", (tid, key)).fetchone()
    hashes = json.loads(row["hashes"]) if row else []
    digest = [len(part), _hash(part)]
    if row and (row["spec"] != spec or (index < len(hashes) and hashes[index] != digest)):
        raise RelayError("idempotency_conflict", "Upload key already used for different input")
    if index > len(hashes):
        raise RelayError("invalid_args", "Send parts in order starting at zero")
    if row and row["artifact_id"]:
        return _receipt(conn, row["artifact_id"])
    data = row["staging"] if row else b""
    cursor = 0
    for length, checksum in hashes:
        if length < 0 or length > PART_LIMIT or _hash(data[cursor:cursor + length]) != checksum:
            raise _corrupt()
        cursor += length
    if cursor != len(data):
        raise _corrupt()
    if index == len(hashes):
        if len(data) + len(part) > BLOB_LIMIT:
            raise RelayError("artifact_too_large", "Artifact exceeds 2 MiB")
        data += part
        hashes.append(digest)
        conn.execute("INSERT OR REPLACE INTO artifact_uploads VALUES (?,?,?,?,?,NULL)",
                     (tid, key, spec, _dumps(hashes), data))
    if len(hashes) == count:
        return data
    return {"thread_id": tid, "complete": False, "next_part_index": len(hashes), "size_bytes": len(data)}


class ArtifactStore(ThreadStore):
    def _extra_schema(self, conn: sqlite3.Connection) -> None:
        for sql in _SCHEMA:
            conn.execute(sql)
        for table, event in (("threads", "INSERT"), ("threads", "UPDATE"), ("messages", "INSERT"), ("artifacts", "INSERT")):
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS revision_{table}_{event} AFTER {event} ON {table}
                BEGIN UPDATE hub_revision SET revision=revision+1 WHERE id=1; END""")

    def _path(self, tid: str, aid: str) -> Path:
        if not _safe_label(tid) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", tid):
            raise _invalid()
        if not re.fullmatch(r"art-\d{8}T\d{6}-[a-f0-9]{12}", aid):
            raise _invalid()
        _unlinked(self.state_path)
        path = self.root / "hub_artifacts" / tid / (aid + ".blob")
        _unlinked(path)
        return path

    def put_artifact(self, thread_id: str, *, name: str, content: str, kind: str = "file",
                     encoding: str = "utf-8", mime_type: str = "application/octet-stream",
                     created_by: str = "coordinator", summary: str = "", expected_sha256: str | None = None,
                     idempotency_key: str | None = None, part_index: int = 0, total_parts: int = 1,
                     metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        if not _safe_label(name) or kind not in KINDS or not _safe_label(thread_id) or "/" in thread_id:
            raise _invalid()
        if not all(isinstance(v, str) and v.strip() and len(v) <= 256 for v in (created_by, mime_type)):
            raise _invalid()
        if not isinstance(summary, str) or len(summary) > 4096 or (metadata is not None and not isinstance(metadata, dict)):
            raise _invalid()
        if type(part_index) is not int or type(total_parts) is not int or not 0 <= part_index < total_parts <= 1024:
            raise _invalid()
        if idempotency_key is None:
            if total_parts > 1:
                raise RelayError("invalid_args", "Multipart uploads require an idempotency key")
        elif not isinstance(idempotency_key, str) or not re.fullmatch(r"[!-~]{1,128}", idempotency_key):
            raise _invalid()
        if expected_sha256 is not None and (
            not isinstance(expected_sha256, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha256)
        ):
            raise _invalid()
        part = _decode(content, encoding)
        try:
            extra = json.dumps(metadata or {}, allow_nan=False, sort_keys=True)
            if len(extra) > 16384:
                raise _invalid()
            fields = dict(thread_id=thread_id, name=name, kind=kind, encoding=encoding, mime_type=mime_type,
                          summary=summary, created_by=created_by, metadata_json=extra)
            return self._publish(fields, idempotency_key, part, part_index, total_parts, expected_sha256)
        except (ValueError, TypeError, RecursionError):
            raise _invalid() from None
        except (OSError, sqlite3.Error):
            raise _corrupt() from None

    def _publish(self, fields: dict[str, Any], key: str | None, part: bytes, index: int, count: int,
                 expected: str | None) -> dict[str, Any]:
        tid, aid = fields["thread_id"], _new_id("art")
        path = self._path(tid, aid)
        with self._connect(write=True) as conn:
            if not self._thread_row(conn, tid):
                raise RelayError("thread_not_found", "Unknown artifact thread")
            data = part
            if key:
                staged = _stage(conn, tid, key, _dumps([fields, count, expected]), part, index, count)
                if isinstance(staged, dict):
                    return staged
                data = staged
            digest = _hash(data)
            if expected and digest != expected.lower():
                raise RelayError("artifact_hash_mismatch", "Expected SHA-256 does not match")
            now = utc_now()
            _insert(conn, "artifacts", dict(fields, artifact_id=aid, size_bytes=len(data), sha256=digest,
                                             storage_relpath=path.relative_to(self.root).as_posix(), created_at=now))
            if key:
                conn.execute("UPDATE artifact_uploads SET staging=NULL, artifact_id=? WHERE thread_id=? AND upload_key=?",
                             (aid, tid, key))
            conn.execute("UPDATE threads SET updated_at=? WHERE thread_id=?", (now, tid))
            result = _receipt(conn, aid)
            write_verified(path, data, digest)
            return result

    def read_artifact(self, artifact_id: str) -> tuple[dict[str, Any], bytes]:
        if not isinstance(artifact_id, str) or not re.fullmatch(r"art-\d{8}T\d{6}-[a-f0-9]{12}", artifact_id):
            raise _invalid()
        row = self._fetch_one("SELECT * FROM artifacts WHERE artifact_id=?", (artifact_id,))
        if not row:
            raise RelayError("artifact_not_found", "Artifact not found")
        try:
            path = self._path(row["thread_id"], artifact_id)
            if path.relative_to(self.root).as_posix() != row["storage_relpath"]:
                raise _corrupt()
            return _metadata(row), _read(path, row["size_bytes"], row["sha256"])
        except (OSError, TypeError, ValueError):
            raise _corrupt() from None

    def get_artifact(self, artifact_id: str, *, offset: int = 0, max_chars: int = 40000) -> dict[str, Any]:
        _require_int(offset, "offset")
        if _require_int(max_chars, "max_chars", 1) > 100000:
            raise _invalid()
        meta, data = self.read_artifact(artifact_id)
        content = data.decode() if meta["encoding"] == "utf-8" else base64.b64encode(data).decode("ascii")
        if offset > len(content):
            raise _invalid()
        end = min(offset + max_chars, len(content))
        return dict(meta, content=content[offset:end], offset=offset, next_offset=end,
                    truncated=end < len(content), sha256_verified=True)

    def list_artifacts(self, thread_id: str, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        _require_int(offset, "offset")
        if _require_int(limit, "limit", 1) > 200:
            raise _invalid()
        rows = self._fetch_all(
            "SELECT artifact_id, thread_id, name, kind, encoding, mime_type, size_bytes, sha256, summary, "
            "created_by, created_at FROM artifacts WHERE thread_id=? ORDER BY rowid DESC LIMIT ? OFFSET ?",
            (thread_id, limit, offset))
        return [dict(row) for row in rows]
