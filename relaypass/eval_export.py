"""Deterministic local failure capture. Never follow artifact paths supplied by a job."""
from __future__ import annotations

import hashlib
import heapq
import json
import os
import re
import sqlite3
import stat
import tempfile
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from .core import RelayError, _severity_of, extract_blocking_findings
from .hub_store import HubStore, _review_dict
from .mcp_repo_tools import redact_secrets
from .store import JOB_ID_RE, JobStore
from .validate import _is_link_or_junction

SCHEMA = "relaypass.failure_case.v1"
KINDS = ("gate", "verify", "review", "annotation")
_HINT = {
    "gate": "Respect scope, commit, secret and size constraints and pass the mechanical gate.",
    "verify": "Run the failing checks again and require successful exit codes.",
    "review": "Resolve blocking findings while preserving existing guarantees.",
    "annotation": "Check the annotated behavior at the indicated diff location.",
}
_RULES = {
    "out_of_scope": r"out.of.scope|outside.*allow|allow.list",
    "deny_glob": r"forbidden path|den(y|ied)",
    "secret_leak": r"secret|private key",
    "forbid_commit": r"commit|head change",
    "git_config_drift": r"git.config|security.key",
    "max_files_changed": r"max.files.changed|file count",
    "max_diff_lines": r"max.diff.lines|diff lines",
    "audit_log_drift": r"audit.log",
}
_TAG = re.compile(r"\[tag:([a-z0-9][a-z0-9_-]{0,47})\]")
_HOME = re.compile(r"(?i)(?:[a-z]:)?/(?:users|home)/([^/\r\n\"'<>]+)")
_PRIVATE = re.compile(r"(?is)-----BEGIN [^-\n]*PRIVATE KEY[^-\n]*-----.*?(?:-----END [^-\n]*PRIVATE KEY[^-\n]*-+|\Z)")
_CREDENTIAL = re.compile(
    r"""(?ix)(?:(?:bearer|token|api[_ -]?key|pass(?:word|wd)|secret(?:[_-]?key)?|private[_-]?key|authorization|
    storage_relpath|user(?:name)?)["']?\s*[:=]|\bbearer\s+|--(?:\w+[-_])?(?:token|api[_-]?key|password|secret)\s+)"""
)
_BLOCK_SCALAR = re.compile(r"^(?P<ind>[|>])(?P<flags>(?:[1-9][+-]?|[+-][1-9]?)?)(?:\s*#.*)?$")
Record = dict[str, Any]


def _strip_diff_prefix(line: str, diff_mode: bool) -> str:
    if diff_mode and line[:1] in ("+", "-", " "):
        return line[1:]
    return line


def _indent_width(body: str) -> int:
    return len(body) - len(body.lstrip(" \t"))


def redact_sensitive_text(text: str) -> str:
    # Remove entire PEM bodies before the shared detector replaces just the header.
    text = redact_secrets(_PRIVATE.sub("[REDACTED]", text))[0]
    source_lines = text.splitlines()
    diff_mode = any(line.startswith(("diff --git ", "@@ ", "+++ ", "--- ")) for line in source_lines) or any(
        _CREDENTIAL.search(line) is not None and (line[:1] == "+" or (line[:1] == "-" and line[1:2] != " "))
        for line in source_lines
    )
    lines: list[str] = []
    mode: str | None = None
    base_indent = 0
    block_indent: int | None = None
    plain_indented = False
    inline_value = False
    fail_closed = False
    for line in source_lines:
        body = _strip_diff_prefix(line, diff_mode)
        match = _CREDENTIAL.search(line)
        if fail_closed:
            lines.append("[REDACTED]")
            continue
        if mode == "block":
            if not body.strip():
                lines.append("[REDACTED]")
                continue
            leading = body[: len(body) - len(body.lstrip(" \t"))]
            if "\t" in leading:
                fail_closed = True
                lines.append("[REDACTED]")
                continue
            indent = _indent_width(body)
            if block_indent is None and indent > base_indent:
                block_indent = indent
                lines.append("[REDACTED]")
                continue
            if block_indent is not None and indent >= block_indent:
                lines.append("[REDACTED]")
                continue
            if block_indent is not None and indent > base_indent:
                fail_closed = True
                lines.append("[REDACTED]")
                continue
            mode = None
        if mode == "plain":
            if not body.strip():
                lines.append("[REDACTED]")
                continue
            if match is None:
                indent = _indent_width(body)
                if indent > base_indent:
                    lines.append("[REDACTED]")
                    plain_indented = True
                    continue
                if not plain_indented and not inline_value:
                    lines.append("[REDACTED]")
                    mode = None
                    continue
                mode = None
        if match is None:
            lines.append(line)
            continue
        lines.append("[REDACTED]")
        remainder = line[match.end():].strip()
        scalar = _BLOCK_SCALAR.match(remainder)
        if scalar:
            mode = "block"
            base_indent = _indent_width(body)
            digit = re.search(r"[1-9]", scalar.group("flags"))
            block_indent = base_indent + int(digit.group()) if digit else None
            fail_closed = False
        else:
            mode = "plain"
            base_indent = _indent_width(body)
            plain_indented = False
            inline_value = bool(remainder)
    return "\n".join(lines)


_PATH_HARD_STOPS = frozenset("\"'<>`\r\n\t,;:!?()[]{}")
_ABS_PATH_START = re.compile(
    r"""(?i)(?:[a-z]:/|//|(?<!<WORKSPACE>)(?<!<HOME>)(?<!<STATE>)(?<![\w./])/(?!/))"""
)
_PATH_EXT = re.compile(r"\.[A-Za-z0-9_]{1,16}$")


def _path_looks_continued(token: str) -> bool:
    token = token.rstrip(".")
    return "/" in token or bool(_PATH_EXT.search(token)) or token.startswith(".")


def _path_end(text: str, start: int, pos: int, *, quoted: bool) -> int:
    if quoted:
        quote = text[start - 1]
        while pos < len(text) and text[pos] not in (quote, "\r", "\n"):
            pos += 1
        return pos
    end = len(text)
    while pos < end:
        ch = text[pos]
        if ch in _PATH_HARD_STOPS:
            break
        if ch == " ":
            j = pos
            while j < end and text[j] == " ":
                j += 1
            if j >= end or text[j] in _PATH_HARD_STOPS or text[j] in "\r\n\t":
                break
            scan = j
            continued_end = -1
            while scan < end:
                if text[scan] in _PATH_HARD_STOPS or text[scan] in "\r\n\t":
                    break
                k = scan
                while k < end and text[k] not in " \t\r\n" and text[k] not in _PATH_HARD_STOPS:
                    k += 1
                if _path_looks_continued(text[scan:k]):
                    continued_end = k
                    break
                if k >= end or text[k] in _PATH_HARD_STOPS or text[k] in "\r\n\t":
                    break
                scan = k
                while scan < end and text[scan] == " ":
                    scan += 1
            if continued_end < 0:
                break
            pos = continued_end
            continue
        pos += 1
    while pos > start and text[pos - 1] == ".":
        pos -= 1
    return pos


def _replace_labeled_paths(value: str, pattern: re.Pattern[str], label: str) -> str:
    out: list[str] = []
    pos = 0
    while True:
        match = pattern.search(value, pos)
        if match is None:
            break
        start, end = match.start(), match.end()
        quoted = start > 0 and value[start - 1] in "\"'"
        tail_end = end
        if end < len(value) and value[end] in "/ \t":
            candidate = _path_end(value, start, end, quoted=quoted)
            if candidate > end:
                tail_end = candidate
        out.append(value[pos:start])
        out.append(label)
        pos = tail_end
    if not out:
        return value
    out.append(value[pos:])
    return "".join(out)


def _replace_abs_paths(value: str) -> str:
    out: list[str] = []
    pos = 0
    while True:
        match = _ABS_PATH_START.search(value, pos)
        if match is None:
            break
        start, end = match.start(), match.end()
        quoted = start > 0 and value[start - 1] in "\"'"
        tail_end = _path_end(value, start, end, quoted=quoted)
        out.append(value[pos:start])
        out.append("<PATH>")
        pos = tail_end if tail_end > start else end
    if not out:
        return value
    out.append(value[pos:])
    return "".join(out)


def sanitize_export_text(text: str, cwd: str | Path | None = None, *, state_dir: Path | None = None,
                         source_cwd: str | None = None, limit: int = 2000) -> str:
    if not isinstance(text, str):
        return ""
    value = redact_sensitive_text(text).replace("\\", "/")
    # JSON-escaped Windows paths may carry doubled separators.
    value = re.sub(r"(?<=[A-Za-z]:)//+[^\n]*", lambda m: re.sub("/+", "/", m[0]), value)
    roots = [(str(p).replace("\\", "/").rstrip("/"), label) for p, label in
             ((cwd, "<WORKSPACE>"), (source_cwd, "<WORKSPACE>"), (state_dir, "<STATE>")) if p]
    users = {m[1].strip() for src in [value, *(p for p, _ in roots)] for m in _HOME.finditer(src)}
    for root, label in sorted(roots, key=lambda pair: -len(pair[0])):
        if root and root != ".":
            flags = re.I if re.match(r"^[A-Za-z]:|^//", root) else 0
            pattern = re.compile(re.escape(root) + r"(?=/|$|[\s:,'\";)])", flags)
            value = _replace_labeled_paths(value, pattern, label)
    value = _replace_labeled_paths(value, _HOME, "<HOME>")
    value = _replace_abs_paths(value)
    value = re.sub(r"\bhub_artifacts/[^\s]+", "<ARTIFACT>", value)
    users.update((os.environ.get("USER", ""), os.environ.get("USERNAME", "")))
    if len(users) > 128:
        return "[REDACTED]"
    for user in sorted(users, key=lambda u: (-len(u), u)):
        if user and len(user) <= 120:
            value = re.sub(r"(?<!\w)" + re.escape(user) + r"(?!\w)", "<USER>", value, flags=re.I)
    return value.encode("utf-8", "replace").decode()[:limit]


def _guard(path: Path) -> None:
    for node in (*reversed(path.absolute().parents), path.absolute()):
        if _is_link_or_junction(node):
            raise RelayError("unsafe_path", "Linked export paths are forbidden")
        try:
            info = node.lstat()
        except FileNotFoundError:
            continue
        if getattr(info, "st_file_attributes", 0) & 0x400 or (
            not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)
        ):
            raise RelayError("unsafe_path", "Unsafe export path")


def _read(path: Path, cap: int = 256000) -> str:
    _guard(path)
    try:
        with path.open("rb") as stream:
            raw = stream.read(cap + 1)
    except FileNotFoundError:
        return ""
    if len(raw) > cap:
        if path.suffix == ".json":
            raise RelayError("export_failed", "Oversized JSON record")
        raw = raw[:cap].rpartition(b"\n")[0]
    return raw.decode("utf-8", "replace")


def _obj(value: Any) -> Record:
    return value if isinstance(value, dict) else {}


def _strings(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _rows(value: Any) -> list[Record]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _hub_rows(db: Path, kind: str) -> Iterator[Record]:
    for suffix in ("", "-wal", "-shm", "-journal"):
        _guard(db.with_name(db.name + suffix))
    if not db.is_file():
        return
    # Avoid creating sidecars on a checkpointed database. A live WAL must be read with its locks.
    query = "?mode=ro"
    if not db.with_name(db.name + "-wal").exists():
        query += "&immutable=1"
    elif not db.with_name(db.name + "-shm").is_file():
        raise RelayError("export_failed", "Cannot read a WAL without its shared-memory index safely")
    table = "external_reviews" if kind == "review" else "diff_annotations"
    with closing(sqlite3.connect(db.absolute().as_uri() + query, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            for row in conn.execute(f"SELECT * FROM {table}"):
                yield _review_dict(row) if kind == "review" else dict(row)


def _timestamp(row: Record, job: Record) -> str:
    if row is job and job.get("updated_at"):
        return job["updated_at"]
    for key in ("timestamp", "ts", "reviewed_at", "created_at", "updated_at"):
        value = row.get(key)
        if isinstance(value, str) and value:
            return value
    return job.get("updated_at") or job.get("created_at") or ""


def _gate(row: Record) -> list[str] | None:
    gate = _obj(row.get("gate") or row.get("gate_details"))
    violations = _strings(gate.get("violations") or row.get("gate_violations") or row.get("violations"))
    if violations or gate.get("passed") is False or row.get("gate_passed") is False or row.get("state") == "gate_failed":
        return violations
    return None


def _failed(verify: Record) -> list[str] | None:
    failed = _strings(verify.get("failed_commands"))
    for result in _rows(verify.get("results")):
        if result.get("passed") is False or result.get("exit_code") or result.get("returncode") or result.get("timed_out"):
            failed.append(str(result.get("command") or "Verification failed"))
    if failed or verify.get("passed") is False or verify.get("verify_passed") is False:
        return list(dict.fromkeys(failed))
    return None


def _round_events(job: Record, folder: Path, kinds: tuple[str, ...]) -> Iterator[tuple[str, str, Record, list[str]]]:
    seen_gate = False
    verify_failures: list[list[str]] = []
    reviews: set[int] = set()
    for pos, row in enumerate(_rows(job.get("rounds")), 1):
        idx = row.get("round_index", pos)
        if type(idx) is not int or idx < 0:
            idx = pos
        directory = folder / "rounds" / f"round_{idx:02d}"
        if "gate" in kinds and (violations := _gate(row)) is not None:
            seen_gate = True
            yield "gate", str(idx), row, violations
        if "verify" in kinds:
            verify = _obj(row.get("verify") or row.get("verification"))
            if not verify and (row.get("kind") == "verify" or "verify_passed" in row):
                verify = row
            if not verify:
                verify = _obj(json.loads(_read(directory / "verify.json", 2_000_000) or "{}"))
            if (failed := _failed(verify)) is not None:
                verify_failures.append(failed)
                yield "verify", str(idx), {**row, **verify}, failed
        if "review" in kinds:
            review = _obj(row.get("review")) or row
            findings = _strings(review.get("blocking_findings")) or extract_blocking_findings(_strings(review.get("findings")))
            if not findings and row.get("kind") in ("review", "reviewer", "rereview"):
                report = _PRIVATE.sub("[REDACTED]", _read(directory / "response.md"))
                findings = extract_blocking_findings(report)
            if findings:
                reviews.add(idx)
                yield "review", str(idx), {**row, **review}, findings
    if "gate" in kinds and not seen_gate and (violations := _gate(job)) is not None:
        yield "gate", "job", job, violations
    if "verify" in kinds:
        last = _obj(job.get("last_verify") or job.get("verify") or job.get("verification")) or job
        failed = _failed(last)
        if (failed is not None and failed not in verify_failures) or (
            job.get("state") == "verify_failed" and not verify_failures
        ):
            yield "verify", "job", last, failed or []
    last = _obj(job.get("last_review"))
    if "review" in kinds and last.get("round_index") not in reviews and not last.get("review_id"):
        findings = _strings(last.get("blocking_findings"))
        if (findings and not reviews) or last.get("verdict") == "CHANGES_REQUESTED":
            yield "review", "last", last, findings or _strings(last.get("findings"))


def _metadata(kind: str, row: Record, items: list[str]) -> tuple[list[str], str]:
    if kind == "gate":
        tags = {tag for v in items for tag, pattern in _RULES.items() if re.search(pattern, v, re.I)}
        return sorted(tags or {"gate_violation"}), "GATE"
    if kind == "verify":
        return ["verify_failed"], "GATE"
    if kind == "annotation":
        tag = row.get("behavior_tag")
        severity = row.get("severity")
        return [tag if isinstance(tag, str) and re.fullmatch("[a-z0-9][a-z0-9_-]{0,47}", tag)
                else "human_annotation"], severity if severity in ("P0", "P1", "P2", "P3") else "P1"
    levels = {"BLOCKER": "P0", "HIGH": "P1", "MEDIUM": "P2", "LOW": "P3"}
    severities = [_severity_of(v) for v in items]
    tags = {"review_blocking"}
    for item in items:
        tags.update(_TAG.findall(item))
        if len(tags) >= 64:
            tags = {"review_blocking", *sorted(tags)[:63]}
            break
    return sorted(tags), min((levels.get(s, s) for s in severities if s), default="P1")


def _case(root: Path, job: Record, kind: str, key: str, row: Record, items: list[str], patch: str) -> Record:
    def clean(value: Any, limit: int = 2000) -> str:
        if isinstance(value, str) and isinstance(job.get("storage_relpath"), str) and job["storage_relpath"]:
            value = value.replace(job["storage_relpath"], "<ARTIFACT>")
        return sanitize_export_text(value, job.get("cwd"), state_dir=root, source_cwd=job.get("source_cwd"), limit=limit)

    tags, severity = _metadata(kind, row, items)
    # A syntactically valid slug can itself be a credential.
    tags = [tag for tag in tags if clean(tag) == tag] or ["human_annotation"]
    identity = json.dumps([job["job_id"], kind, key]).encode()
    policy = {**job, **_obj(job.get("policy"))}
    constraints: Record = {}
    for field in ("allow_globs", "deny_globs"):
        constraints[field] = [clean(v, 512) for v in _strings(policy.get(field))[:50]]
    for field in ("block_secrets", "forbid_commit", "max_files_changed", "max_diff_lines"):
        value = policy.get(field)
        if type(value) in (bool, int):
            constraints[field] = value
    context = (row.get("context_excerpt") or row.get("comment") or row.get("summary")
               or _obj(row.get("parsed")).get("summary") or job.get("context_excerpt") or job.get("brief") or job.get("summary"))
    result: Record = {
        "schema_version": SCHEMA, "case_id": "fc-" + hashlib.sha256(identity).hexdigest()[:16],
        "source_kind": kind, "behavior_tags": tags, "severity": severity,
        **{name: clean(row.get(name) or job.get(name), 128) for name in ("backend", "model", "effort")},
        "context_excerpt": clean(context), "diff_excerpt": clean(patch, 4000),
        "violations_or_findings": [clean(v, 1000) for v in items[:32]],
        "mechanical_constraints": constraints, "rubric_hint": _HINT[kind],
    }
    if kind == "annotation":
        result.update(path=clean(row["path"], 512), line=row["line"] if type(row["line"]) is int else 0,
                      side=clean(row["side"], 3), line_excerpt=clean(row["line_excerpt"], 512), comment=clean(row["comment"]))
    return result


def _cases(root: Path, db: Path, kinds: tuple[str, ...], since_days: int | None) -> Iterator[Record]:
    now = datetime.now(timezone.utc)
    jobs = root / "jobs"
    _guard(jobs)
    mirrors: set[tuple[str, str]] = set()

    @lru_cache(maxsize=2)
    def patch(jid: str) -> str:
        return _read(jobs / jid / "changes.patch")

    def emit(job: Record, kind: str, key: str, row: Record, items: list[str]) -> Iterator[Record]:
        try:
            dt = datetime.fromisoformat(_timestamp(row, job))
            dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError, OverflowError):
            dt = None
        if since_days is not None and (dt is None or (now - dt).total_seconds() > since_days * 86400):
            return
        excerpt = row.get("diff_excerpt") or job.get("diff_excerpt") or patch(job["job_id"])
        case = _case(root, job, kind, key, row, items, excerpt)
        case["ts"] = dt.isoformat(timespec="microseconds") if dt else ""
        yield case

    @lru_cache(maxsize=2)
    def load(jid: str) -> Record:
        job = _obj(json.loads(_read(jobs / jid / "job.json", 32_000_000) or "{}"))
        if job and job.get("job_id") != jid:
            raise RelayError("invalid_job_id", "Job identity mismatch")
        return job

    if jobs.is_dir() and set(kinds) - {"annotation"}:
        for folder in jobs.iterdir():
            if not JOB_ID_RE.fullmatch(folder.name):
                continue
            _guard(folder)
            if not folder.is_dir() or not (job := load(folder.name)):
                continue
            for kind, key, row, findings in _round_events(job, folder, kinds):
                yield from emit(job, kind, key, row, findings)
            if "review" in kinds:
                last = _obj(job.get("last_review"))
                history = _rows(job.get("external_reviews"))
                if last.get("review_id"):
                    history.append(last)
                for pos, row in enumerate(history):
                    rid = str(row.get("review_id") or f"external-{pos}")
                    if row.get("verdict") == "CHANGES_REQUESTED" and (folder.name, rid) not in mirrors:
                        mirrors.add((folder.name, rid))
                        yield from emit(job, "review", rid, row, _strings(row.get("findings") or row.get("blocking_findings")))

    for kind in ("annotation", "review"):
        if kind not in kinds:
            continue
        for row in _hub_rows(db, kind):
            jid = row["job_id"]
            if not isinstance(jid, str) or not JOB_ID_RE.fullmatch(jid):
                raise RelayError("invalid_job_id", "Invalid Hub job identity")
            if kind == "review":
                key = row["review_id"]
                if row["verdict"] != "CHANGES_REQUESTED" or (jid, key) in mirrors:
                    continue
                findings = _strings(row["findings"] or row["blocking_findings"])
            else:
                key = row["annotation_id"]
                findings = [row["comment"]]
            yield from emit(load(jid) or {"job_id": jid}, kind, key, row, findings)


def export_failure_cases(store: JobStore, hub: HubStore | None = None, *, since_days: int | None = None,
                         kinds: tuple[str, ...] = KINDS, limit: int = 500) -> Record:
    return _export(store.root, hub.db_path if hub else store.root / "hub.db", since_days, kinds, limit)


def _export(root: Path, db: Path, since_days: int | None, kinds: tuple[str, ...], limit: int) -> Record:
    if (type(limit) is not int or not 1 <= limit <= 5000 or not kinds or any(k not in KINDS for k in kinds)
            or (since_days is not None and (type(since_days) is not int or since_days < 1))):
        raise RelayError("invalid_args", "Expected a valid kind, limit 1..5000 and positive since-days")
    try:
        cases = heapq.nlargest(limit, _cases(root, db, kinds, since_days), key=lambda r: (r["ts"], r["case_id"]))
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        raise RelayError("export_failed", "Could not safely read local failure records") from exc
    return _report(cases)


def _report(cases: list[Record]) -> Record:
    return {"schema_version": SCHEMA, "count": len(cases),
            "by_kind": dict(Counter(c["source_kind"] for c in cases)),
            "by_tag": dict(Counter(t for c in cases for t in c["behavior_tags"])), "cases": cases}


def _render(cases: Record, fmt: str) -> Iterator[str]:
    if fmt not in ("jsonl", "json"):
        raise RelayError("invalid_args", "Expected jsonl or json")
    for record in [cases] if fmt == "json" else cases["cases"]:
        yield json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"


def write_failure_cases(cases: Record | list[Record], output_path: Path, fmt: str = "jsonl") -> None:
    """Write an export_failure_cases report or its already sanitized case list."""
    if isinstance(cases, list):
        cases = _report(cases)
    path = output_path.absolute()
    temp = None
    try:
        _guard(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        _guard(path)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as f:
            temp = Path(f.name)
            f.writelines(_render(cases, fmt))
        _guard(path)
        temp.replace(path)
    except OSError as exc:
        raise RelayError("export_failed", "Could not atomically write the export") from exc
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def run_export(root: Path, *, output: Path | None, fmt: str, kinds: list[str] | None,
               since_days: int | None, limit: int) -> int:
    # Both store constructors create or migrate state. CLI capture must work without either.
    root = root.expanduser().absolute()
    selected = KINDS if not kinds or "all" in kinds else tuple(kinds)
    result = _export(root, root / "hub.db", since_days, selected, limit)
    if output is None:
        for line in _render(result, fmt):
            print(line, end="")
    else:
        _guard(output)
        if output.resolve().is_relative_to(root.resolve()):
            relative = output.resolve().relative_to(root.resolve())
            if (not relative.parts or relative.parts[0].lower().startswith(("hub.db", "active.", "hub_artifacts"))
                    or relative.parts[0].lower() in ("jobs", "flows") or output.exists()):
                raise RelayError("unsafe_path", "Refusing to overwrite local state")
        write_failure_cases(result, output, fmt)
    return 0
