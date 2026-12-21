"""Bounded local workbench data and actions, independent of HTTP transport."""

from __future__ import annotations

import hashlib
import math
import os
import re
import stat
from pathlib import Path
from typing import Any

from .apply import apply_job_patch, check_patch_overlaps
from .core import RelayError, extract_blocking_findings
from .eval_export import redact_sensitive_text
from .hub_artifacts import _unlinked
from .hub_cli import build_workbench_snapshot
from .hub_review import (
    apply_external_review_to_job,
    build_external_rework_prompt,
    normalize_external_review,
    xray_review_id,
)
from .hub_store import HubStore
from .hub_workbench import build_handoff_prompt
from .mcp_repo_tools import redact_secrets
from .policy import matches_any
from .policy_content import _unquote_git_path
from .runner import revert_job
from .store import ACTIVE_JOB_STATES, JobStore
from .validate import _is_link_or_junction

_LIMIT = 200
_MAX_DIFF_BYTES = 256_000
_SNAPSHOT_BUDGET = 512_000
_MAX_CONTEXT_BYTES = 49_000
_GATE_VIOLATION = "Potential secret detected ("
_FILE_PART = re.compile(r'(?:"(?:[^"\\]|\\.)*"|[^\s]+)')
_HUNK = re.compile(r"^@@ -[0-9]+(?:,[0-9]+)? \+[0-9]+(?:,[0-9]+)? @@")
_LINE_KIND = {"+": "add", "-": "del", " ": "context", "\\": "meta"}
_INACTIVE = frozenset({"accepted", "reverted", "cancelled"})
_MAX_EVIDENCE_ITEMS = 40
_MAX_EVIDENCE_TEXT = 4096


def _int_range(name: str, value: int, lower: int, upper: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lower <= value <= upper:
        raise RelayError("invalid_args", f"{name} must be an integer in {lower}..{upper}")
    return value


def _bytes_prefix(value: str, limit: int) -> str:
    return value.encode("utf-8", errors="replace")[:limit].decode("utf-8", errors="ignore")


def _safe_text(value: Any, limit: int = _MAX_EVIDENCE_TEXT) -> str:
    if not isinstance(value, str):
        return ""
    # A scan boundary must not expose a partial match. Drop its incomplete line.
    scan = _bytes_prefix(value, max(limit, _MAX_CONTEXT_BYTES) + 1024)
    if len(scan) != len(value):
        scan = scan.rsplit("\n", 1)[0] if "\n" in scan else ""
    return _bytes_prefix(redact_secrets(scan)[0], limit)


def _records(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _string_list(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _safe_strings(value: Any) -> list[str]:
    return [_safe_text(item) for item in _string_list(value)[:_MAX_EVIDENCE_ITEMS]]


def _safe_evidence(value: Any, *, depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return _safe_text(value)
    if depth >= 3:
        return None
    if isinstance(value, list):
        return [_safe_evidence(item, depth=depth + 1) for item in value[:_MAX_EVIDENCE_ITEMS]]
    if isinstance(value, dict):
        return {
            _safe_text(key, 120): _safe_evidence(item, depth=depth + 1)
            for key, item in list(value.items())[:_MAX_EVIDENCE_ITEMS]
            if isinstance(key, str)
        }
    return None


def _job_artifact(store: JobStore, job_id: str, name: str) -> Path | None:
    path = store.job_dir(job_id) / name
    try:
        if any(_is_link_or_junction(part) for part in (store.jobs_dir, path.parent, path)):
            return None
        if not path.resolve(strict=True).is_relative_to(store.root):
            return None
        if not stat.S_ISREG(path.stat().st_mode):
            return None
    except (OSError, RuntimeError):
        return None
    return path


def _patch_prefix(store: JobStore, job_id: str, limit: int) -> tuple[str, bool]:
    patch = _job_artifact(store, job_id, "changes.patch")
    if patch is None or limit == 0:
        return "", patch is not None
    try:
        with patch.open("rb") as handle:
            raw = handle.read(limit + 1)
    except OSError:
        return "", False
    truncated = len(raw) > limit
    if truncated:
        # Only expose complete lines, so the last line cannot expose a partial secret.
        raw = raw[:limit].rpartition(b"\n")[0]
    decoded = raw.decode("utf-8", errors="replace")
    redacted = redact_secrets(decoded)[0]
    if len(redacted.encode("utf-8")) > limit:
        return _bytes_prefix(redacted, limit).rpartition("\n")[0], True
    return redacted, truncated


def _ticket_row(raw: dict[str, Any], kind: str) -> dict[str, Any]:
    ident = _safe_text(raw.get(f"{kind}_id"), 120)
    thread = _safe_text(raw.get("thread_id"), 120)
    return {
        "kind": kind,
        "id": ident,
        "thread_id": thread,
        "job_id": _safe_text(raw.get("job_id"), 64),
        "title": _safe_text(raw.get("question") if kind == "decision" else raw.get("summary")),
        "options": _safe_strings(raw.get("options")),
        "context_packet": _safe_text(raw.get("context_packet"), _MAX_CONTEXT_BYTES),
        "diff_excerpt": _safe_text(raw.get("diff_excerpt"), 32_768),
        "handoff_prompt": build_handoff_prompt(kind, ident, thread or None),
        "status": _safe_text(raw.get("status"), 30),
        "requested_by": _safe_text(raw.get("requested_by"), 160),
        "created_at": _safe_text(raw.get("created_at"), 40),
        "action": _safe_text(raw.get("action"), 160),
    }


def _clean_view(raw: dict[str, Any], fields: dict[str, int], lists: tuple[str, ...] = ()) -> dict[str, Any]:
    out = dict(raw)
    for key, cap in fields.items():
        if key in out and isinstance(out[key], str):
            out[key] = _safe_text(out[key], cap)
    for key in lists:
        if key in out:
            out[key] = _safe_strings(out[key])
    return out


def _clean_decision(raw: dict[str, Any]) -> dict[str, Any]:
    return _clean_view(
        raw,
        {"question": 4096, "context_packet": _MAX_CONTEXT_BYTES, "diff_excerpt": 32_768,
         "requested_by": 160, "decision": 4096, "rationale": 4096, "decided_by": 160},
        ("options", "must_preserve"),
    )


def _clean_review(raw: dict[str, Any]) -> dict[str, Any]:
    return _clean_view(
        raw, {"reviewer": 160, "summary": 4096, "body": 4096}, ("findings", "blocking_findings", "must_preserve"),
    )


def _worker_alive(
    store: JobStore, job: dict[str, Any], active: dict[str, dict[str, Any]],
) -> bool | None:
    job_id = job.get("job_id")
    if not isinstance(job_id, str) or not job_id or job.get("state") not in ACTIVE_JOB_STATES:
        return None
    if job_id in active:
        return True
    try:
        raw_job = store.load_job(job_id)
    except (RelayError, OSError, ValueError):
        return None
    runner_pid = raw_job.get("runner_pid")
    if isinstance(runner_pid, int) and not isinstance(runner_pid, bool) and runner_pid > 0:
        return not store.is_job_stale_running(raw_job, active_slots=active)
    return None


def build_ui_state(
    store: JobStore, hub: HubStore, *, limit: int = 50, max_diff_chars: int = 64000,
) -> dict[str, Any]:
    """Build the legacy snapshot plus a unified pending-ticket inbox."""
    limit = _int_range("limit", limit, 1, _LIMIT)
    cap = _int_range("max_diff_chars", max_diff_chars, 0, _MAX_DIFF_BYTES)
    # Reuse the existing schema, not its unsanitized per-job patch excerpts.
    snapshot = build_workbench_snapshot(_SnapshotStore(store), hub, limit=limit, max_diff_chars=0)
    snapshot["pending_decisions"] = [_clean_decision(row) for row in snapshot["pending_decisions"]]
    snapshot["pending_approvals"] = [
        _clean_view(row, {"summary": 4096, "requested_by": 160, "action": 160})
        for row in snapshot["pending_approvals"]
    ]
    snapshot["threads"] = [
        _clean_view(row, {"title": 4096, "goal": 4096, "cwd": 1024}, ("must_preserve",))
        for row in snapshot["threads"]
    ]
    snapshot["external_reviews"] = [_clean_review(row) for row in snapshot["external_reviews"]]
    try:
        active = store.active_slots()
    except OSError:
        active = {}
    budget = _SNAPSHOT_BUDGET
    for job in snapshot["jobs"]:
        excerpt, partial = _patch_prefix(store, job["job_id"], min(cap, budget)) if job["job_id"] else ("", False)
        job["diff_excerpt"] = excerpt
        job["diff_truncated"] = partial
        job["gate_details"] = _safe_text(job.get("gate_details"))
        job["worker_alive"] = _worker_alive(store, job, active)
        budget -= len(excerpt.encode("utf-8"))
    inbox = [
        *(_ticket_row(row, "approval") for row in snapshot["pending_approvals"]),
        *(_ticket_row(row, "decision") for row in snapshot["pending_decisions"]),
    ]
    snapshot["inbox"] = inbox
    return snapshot


def build_ui_thread(store: JobStore, hub: HubStore, thread_id: str) -> dict[str, Any]:
    """Read collaboration state and join persisted execution state, without writes."""
    thread = hub.get_thread(_identifier(thread_id, "thread_id"), include_details=True)
    cleaned = _clean_view(thread, {"title": 4096, "goal": 4096, "cwd": 1024, "created_by": 160}, ("must_preserve",))
    # Metadata is not required by this view. Keep the field without publishing arbitrary payloads.
    cleaned["metadata"] = {}
    job_id = thread.get("job_id")
    cleaned["exec_state"] = None
    if isinstance(job_id, str) and job_id:
        try:
            cleaned["exec_state"] = _safe_text(_load_job(store, job_id).get("state"), 80)
        except RelayError as exc:
            if exc.code not in {"job_not_found", "invalid_job_id", "unsafe_path"}:
                raise
    cleaned["decisions"] = [_clean_decision(row) for row in hub.list_decisions(thread_id=thread_id, limit=20)]
    cleaned["approvals"] = [
        _clean_view(
            {key: val for key, val in row.items() if key != "payload"},
            {"summary": 4096, "decision_note": 4096, "action": 160, "requested_by": 160, "decided_by": 160},
        )
        for row in hub.list_approvals(thread_id=thread_id, limit=20)
    ]
    cleaned["reviews"] = [_clean_review(row) for row in hub.list_external_reviews(thread_id=thread_id, limit=20)]
    return cleaned


def _diff_names(line: str) -> tuple[str, str]:
    text = line[len("diff --git "):]
    fields = _FILE_PART.findall(text)
    if len(fields) == 2:
        left, right = (_unquote_git_path(piece) for piece in fields)
        return left.removeprefix("a/"), right.removeprefix("b/")
    # Git does not quote names merely because they contain spaces. Try an exact pair.
    for match in re.finditer(" b/", text):
        i = match.start()
        if text.startswith("a/") and text[2:i] == text[i + 3:]:
            return text[2:i], text[i + 3:]
    old, sep, new = text.partition(" b/")
    return old.removeprefix("a/"), new if sep else old.removeprefix("a/")


def _header_path(line: str) -> str:
    raw = _unquote_git_path(line[4:].split("\t", 1)[0])
    if raw == "/dev/null":
        return ""
    return raw[2:] if raw.startswith(("a/", "b/")) else raw


def _file_scope(paths: list[str], allow: list[str], deny: list[str]) -> str:
    if any(matches_any(path, deny) for path in paths):
        return "denied"
    if allow and any(not matches_any(path, allow) for path in paths):
        return "out-of-scope"
    return "allowed" if paths else "out-of-scope"


def _parse_file(old: str, new: str, body: list[str], allow: list[str], deny: list[str]) -> dict[str, Any]:
    status = "modified"
    added = removed = 0
    hunks: list[dict[str, Any]] = []
    lines: list[dict[str, str]] | None = None
    for line in body:
        if _HUNK.match(line):
            lines = []
            hunks.append({"header": line, "lines": lines})
        elif lines is not None:
            kind = _LINE_KIND.get(line[:1])
            if kind:
                lines.append({"kind": kind, "text": line if kind == "meta" else line[1:]})
                added += int(kind == "add")
                removed += int(kind == "del")
        elif line.startswith("--- "):
            old = _header_path(line)
        elif line.startswith("+++ "):
            new = _header_path(line)
        elif line.startswith("new file mode "):
            status = "added"
        elif line.startswith("deleted file mode "):
            status = "deleted"
        elif line.startswith(("rename from ", "copy from ")):
            old = _unquote_git_path(line.split(" ", 2)[2])
            status = "renamed" if line.startswith("rename ") else "copied"
        elif line.startswith(("rename to ", "copy to ")):
            new = _unquote_git_path(line.split(" ", 2)[2])
    if not old or status == "added":
        old, status = "", "added"
    if not new or status == "deleted":
        new, status = "", "deleted"
    paths = [path for path in (old, new) if path]
    scope = _file_scope(paths, allow, deny)
    return {
        "path": _safe_text(new or old), "old_path": _safe_text(old) if old != new else "", "status": status,
        "scope": scope, "added": added, "removed": removed, "hunks": hunks,
    }


def _patch_files(patch: str, allow: list[str], deny: list[str]) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    names: tuple[str, str] | None = None
    body: list[str] = []
    # Split only on LF: U+2028 etc. can be a literal character in Git data.
    for line in patch.split("\n"):
        line = line.removesuffix("\r")
        if line.startswith("diff --git "):
            if names is not None:
                files.append(_parse_file(*names, body, allow, deny))
            names, body = _diff_names(line), []
        elif names is not None:
            body.append(line)
    if names is not None:
        files.append(_parse_file(*names, body, allow, deny))
    return files


def _latest_gate(job: dict[str, Any]) -> dict[str, Any]:
    for round_data in reversed(_records(job.get("rounds"))):
        gate = round_data.get("gate")
        if isinstance(gate, dict) and isinstance(gate.get("passed"), bool):
            return gate
    return {}


def _gate_view(job: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    gate = _latest_gate(job)
    verify = job.get("last_verify")
    state = job.get("state")
    if state == "gate_failed" or gate.get("passed") is False:
        gate_state = "GATE_FAILED"
    elif state == "verify_failed" or (isinstance(verify, dict) and verify.get("passed") is False):
        gate_state = "VERIFY_FAILED"
    elif gate.get("passed") is True:
        gate_state = "PASS"
    else:
        gate_state = "UNKNOWN"
    persisted = job.get("gate_details")
    raw_details = persisted if isinstance(persisted, dict) else {}
    violations = list(dict.fromkeys(
        _string_list(gate.get("violations")) + _string_list(raw_details.get("violations"))
    ))
    return gate_state, {
        "recorded": _safe_evidence(persisted),
        "allow_globs": _safe_strings(job.get("allow_globs")),
        "deny_globs": _safe_strings(job.get("deny_globs")),
        "violations": _safe_strings(violations),
        "block_secrets": job.get("block_secrets") is True,
        "secret_findings": _safe_strings([v for v in violations if v.startswith(_GATE_VIOLATION)]),
        "git_config_drift": _safe_strings([v for v in violations if "(.git/config)" in v or "security-key" in v]),
        "head_before": _safe_text(gate.get("head_before"), 100),
        "head_after": _safe_text(gate.get("head_after"), 100),
    }


def _review_view(hub: HubStore, job: dict[str, Any], job_id: str) -> dict[str, list[str]]:
    external = hub.list_external_reviews(job_id=job_id, limit=1)
    source = job.get("last_review")
    recent = _records(job.get("external_reviews"))
    if not isinstance(source, dict):
        source = recent[-1] if recent else (external[0] if external else {})
    findings = _string_list(source.get("findings"))
    blocking = list(dict.fromkeys(_string_list(source.get("blocking_findings")) + extract_blocking_findings(findings)))
    blocking_set = set(blocking)
    advisory = list(dict.fromkeys(
        item for item in [*_string_list(source.get("advisory_findings")), *findings] if item not in blocking_set
    ))
    return {"blocking": _safe_strings(blocking), "advisory": _safe_strings(advisory)}


def _checkout_key(job: dict[str, Any]) -> str:
    raw = job.get("source_cwd") or job.get("cwd")
    if not isinstance(raw, str) or not raw:
        return ""
    return os.path.normcase(os.path.normpath(raw))


def _overlap_view(store: JobStore, job: dict[str, Any], job_id: str) -> dict[str, list[str]]:
    checkout = _checkout_key(job)
    if not checkout:
        return {}
    peers = []
    for peer in _SnapshotStore(store).list_jobs(limit=_LIMIT):
        ident = peer.get("job_id")
        if not isinstance(ident, str) or ident == job_id or peer.get("state") in _INACTIVE:
            continue
        if peer.get("use_worktree") and _checkout_key(peer) == checkout:
            if _job_artifact(store, ident, "changes.patch"):
                peers.append(ident)
    if not peers:
        return {}
    try:
        result = check_patch_overlaps(store, [job_id, *peers])
    except RelayError as exc:
        if exc.code == "job_not_found":  # A peer can be pruned while reading.
            return {}
        raise
    return {
        _safe_text(path): ids for path, ids in result["overlaps"].items() if job_id in ids
    }


def _load_job(store: JobStore, job_id: str) -> dict[str, Any]:
    job_id = store.validate_job_id(_identifier(job_id, "job_id"))
    if _job_artifact(store, job_id, "job.json") is None:
        raise RelayError("job_not_found", f"No regular job record for {job_id!r}")
    job = store.load_job(job_id)
    if not isinstance(job, dict) or job.get("job_id") != job_id:
        raise RelayError("invalid_args", "Job record identity does not match its directory")
    return job


class _SnapshotStore(JobStore):
    """A job-record-only view for the legacy snapshot's two read methods."""

    def __init__(self, store: JobStore):
        self._source = store
        self.root = store.root
        self.jobs_dir = store.jobs_dir

    def load_job(self, job_id: str) -> dict[str, Any]:
        return _load_job(self._source, job_id)

    def list_jobs(self, *, limit: int = 30) -> list[dict[str, Any]]:
        jobs: list[dict[str, Any]] = []
        try:
            for directory in self.jobs_dir.iterdir():
                try:
                    jobs.append(self.load_job(directory.name))
                except (RelayError, OSError, ValueError):
                    continue
        except OSError:
            return []
        jobs.sort(key=lambda job: str(job.get("updated_at") or job.get("created_at") or ""), reverse=True)
        return jobs[:limit]


def _file_evidence(patch: str, job: dict[str, Any]) -> list[dict[str, Any]]:
    allow, deny = _string_list(job.get("allow_globs")), _string_list(job.get("deny_globs"))
    files = _patch_files(patch, allow, deny)
    known = {value for file in files for value in (file["path"], file["old_path"]) if value}
    for path in _string_list(job.get("touched_files")):
        safe = _safe_text(path)
        if safe and safe not in known:
            files.append({
                "path": safe, "old_path": "", "status": "unknown", "scope": _file_scope([path], allow, deny),
                "added": 0, "removed": 0, "hunks": [],
            })
            known.add(safe)
    return files


def _annotation_view(row: dict[str, Any]) -> dict[str, Any]:
    return {key: _safe_text(redact_sensitive_text(value), 8192) if isinstance(value, str) else value
            for key, value in row.items()}


def _finding(row: dict[str, Any]) -> str:
    suffix = f" [tag:{row['behavior_tag']}]" if row["behavior_tag"] else ""
    comment = " ".join(row["comment"].splitlines())
    return f"[{row['severity']}] {row['path']}:{row['line']} ({row['side']}){suffix}: {comment}"


def action_annotations(
    store: JobStore, hub: HubStore, job_id: str, verb: str, body: dict[str, Any],
) -> dict[str, Any]:
    _unlinked(store.job_file(job_id))
    _load_job(store, job_id)
    if verb == "annotations":
        if not {"path", "line", "comment"} <= body.keys():
            raise RelayError("invalid_args", "Expected path, line and comment")
        row = hub.create_diff_annotation(job_id, **body)
        return {"ok": True, "annotation": _annotation_view(row)}
    if verb == "annotations/delete":
        deleted = hub.delete_diff_annotation(job_id, body.get("annotation_id", ""))
        return {"ok": True, "annotation_id": deleted["annotation_id"]}
    if verb != "annotations/submit-rework":
        raise RelayError("invalid_args", "Unknown annotation action")
    ids = body.get("annotation_ids")
    if "annotation_ids" in body and (not isinstance(ids, list) or not ids
                                     or any(not isinstance(a, str) for a in ids) or len(set(ids)) != len(ids)):
        raise RelayError("invalid_args", "Expected a non-empty list of distinct annotation IDs")
    summary = body.get("summary", "")
    if not isinstance(summary, str) or len(summary) > 2000 or re.search(r"[\x00\ud800-\udfff]", summary):
        raise RelayError("invalid_args", "Invalid summary")
    tid = hub.validate_id(body["thread_id"], "thread_id") if "thread_id" in body else None
    reviewer = "workbench-xray"
    for path in (store.active_path, store.lock_path, store.lock_path.with_name(store.lock_path.name + ".guard"),
                 store.job_dir(job_id) / "events.jsonl"):
        _unlinked(path)
    wanted = set(ids) if ids is not None else None
    clean_summary = redact_sensitive_text(summary)
    # Claim the job before reading its state; commit Hub before mutating job.json.
    with store.hold_job(job_id, op="submit-rework"):
        job = _load_job(store, job_id)
        if job.get("state") in ACTIVE_JOB_STATES:
            raise RelayError("job_running", "Job is active")
        if job.get("state") in _INACTIVE:
            raise RelayError("job_terminal", f"Cannot record external review for terminal job state {job.get('state')!r}")
        recorded_ids = {
            e.get("review_id") for e in (job.get("external_reviews") or [])
            if isinstance(e, dict) and isinstance(e.get("review_id"), str)
        }
        with hub._connect(write=True) as conn:
            if tid and hub._require_thread(conn, tid)["job_id"] not in (None, job_id):
                raise RelayError("invalid_args", f"Thread {tid!r} belongs to another job")
            rows = [_annotation_view(dict(row)) for row in conn.execute(
                "SELECT * FROM diff_annotations WHERE job_id=? AND status='open' "
                "ORDER BY path,line,created_at,annotation_id", (job_id,),
            ) if wanted is None or row["annotation_id"] in wanted]
            rid: str | None = None
            if rows and (wanted is None or len(rows) == len(wanted)):
                rid = xray_review_id(
                    job_id=job_id, annotation_ids=[r["annotation_id"] for r in rows], summary=summary, reviewer=reviewer,
                )
            elif not rows:
                if ids is not None:
                    cand = xray_review_id(job_id=job_id, annotation_ids=ids, summary=summary, reviewer=reviewer)
                    hit = conn.execute("SELECT review_id FROM external_reviews WHERE review_id=?", (cand,)).fetchone()
                    rid = cand if hit is not None else None
                else:
                    for hit in conn.execute(
                        "SELECT review_id FROM external_reviews WHERE job_id=? AND reviewer=? AND summary=? "
                        "AND review_id LIKE 'xray-%' ORDER BY created_at DESC, review_id DESC",
                        (job_id, reviewer, clean_summary),
                    ).fetchall():
                        if hit["review_id"] not in recorded_ids:
                            rid = hit["review_id"]
                            break
                if rid is not None:
                    rows = [_annotation_view(dict(row)) for row in conn.execute(
                        "SELECT * FROM diff_annotations WHERE job_id=? AND status='submitted' "
                        "AND submitted_review_id=? ORDER BY path,line,created_at,annotation_id", (job_id, rid),
                    ) if wanted is None or row["annotation_id"] in wanted]
            if not rows or rid is None or (wanted is not None and len(rows) != len(wanted)):
                raise RelayError("annotation_conflict", "Refresh and select open annotations for this job")
            review = normalize_external_review(
                verdict="CHANGES_REQUESTED", summary=clean_summary, findings=[_finding(r) for r in rows],
            )
            recorded = hub.record_external_review(
                job_id=job_id, thread_id=tid, reviewer=reviewer, verdict=review["verdict"], summary=review["summary"],
                findings=review["findings"], blocking_findings=review["blocking_findings"], review_id=rid, _conn=conn,
            )
            hub.mark_diff_annotations_submitted(job_id, [r["annotation_id"] for r in rows], rid, _conn=conn)
            count = len(rows)
            review["must_preserve"] = [_safe_text(redact_sensitive_text(pin)) for pin in recorded["must_preserve"]]
            blocking = review["blocking_findings"]
            prompt = build_external_rework_prompt(
                reviewer=reviewer, blocking_findings=blocking, must_preserve=review["must_preserve"],
            ) if blocking else ""
        # Hub state is committed; apply to job.json idempotently (retry reconciles either side).
        apply_external_review_to_job(store, job_id=job_id, review=review, reviewer=reviewer, review_id=rid)
    return {"ok": True, "review_id": rid, "submitted_count": count, "blocking_findings": blocking,
            "advisory_findings": review["advisory_findings"], "rework_prompt": prompt}


def build_job_xray(
    store: JobStore, hub: HubStore, job_id: str, *, max_diff_chars: int = 128000,
) -> dict[str, Any]:
    """Read a job's bounded, redacted patch and persisted gate evidence."""
    cap = _int_range("max_diff_chars", max_diff_chars, 0, _MAX_DIFF_BYTES)
    job = _load_job(store, job_id)
    gate_state, gate_details = _gate_view(job)
    patch, truncated = _patch_prefix(store, job_id, cap)
    files = _file_evidence(patch, job)
    return {
        "job_id": job_id, "state": _safe_text(job.get("state"), 80),
        "gate_state": gate_state, "gate_details": gate_details,
        "verify": _safe_evidence(job.get("last_verify")), "reviews": _review_view(hub, job, job_id),
        "overlaps": _overlap_view(store, job, job_id), "files": files,
        "truncated": truncated, "file_count": len(files),
        "annotations": [_annotation_view(r) for r in hub.list_diff_annotations(job_id, limit=2**63 - 1)],
    }


def _stamp(path: Path) -> str:
    try:
        info = path.lstat()
    except OSError:
        return "-"
    return f"{info.st_mtime_ns}:{info.st_ctime_ns}:{info.st_size}:{info.st_ino}"


def compute_state_revision(store: JobStore, hub: HubStore) -> str:
    """Cheap metadata-only invalidation for snapshot/UI evidence changes."""
    digest = hashlib.sha256()
    # Timestamps alone can miss multiple Hub writes within one filesystem tick.
    revision = hub._fetch_one("SELECT revision FROM hub_revision WHERE id=1", ())
    if revision is not None:
        digest.update(str(revision[0]).encode("ascii"))
    db_path = hub.db_path
    roots = (db_path, db_path.with_name(db_path.name + "-wal"), store.jobs_dir)
    for item in roots:
        digest.update((_stamp(item) + "\0").encode("ascii"))
    try:
        jobs = sorted(store.jobs_dir.iterdir()) if not _is_link_or_junction(store.jobs_dir) else []
        for directory in jobs:
            if not directory.is_dir() or _is_link_or_junction(directory):
                continue
            digest.update(os.fsencode(directory.name) + b"\0")
            for name in ("job.json", "changes.patch"):
                digest.update((_stamp(directory / name) + "\0").encode("ascii"))
    except OSError:
        pass
    return digest.hexdigest()


def _identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RelayError("invalid_args", f"{label} must be a non-empty string")
    return value


def action_approve(
    hub: HubStore, approval_id: str, *, decided_by: str = "local_user", note: str = "",
) -> dict[str, Any]:
    return hub.decide_approval(_identifier(approval_id, "approval_id"), approve=True, decided_by=decided_by, note=note)


def action_reject(
    hub: HubStore, approval_id: str, *, decided_by: str = "local_user", reason: str = "",
) -> dict[str, Any]:
    return hub.decide_approval(
        _identifier(approval_id, "approval_id"), approve=False, decided_by=decided_by, note=reason,
    )


def action_resolve_decision(
    hub: HubStore, decision_id: str, *, decision: str, rationale: str = "", decided_by: str = "local_user",
    must_preserve: list[str] | None = None,
) -> dict[str, Any]:
    return hub.submit_decision(
        _identifier(decision_id, "decision_id"), decision=decision, rationale=rationale,
        decided_by=decided_by, must_preserve=must_preserve,
    )


def action_apply_job(store: JobStore, job_id: str, *, target_cwd: Path | None = None) -> dict[str, Any]:
    job = _load_job(store, job_id)
    patch = _job_artifact(store, job_id, "changes.patch")
    recorded_path = job.get("patch_path")
    if patch is None or not isinstance(recorded_path, str):
        raise RelayError("patch_not_found", "No matching exported patch for this job")
    try:
        recorded_resolved = Path(recorded_path).expanduser().resolve(strict=True)
        patch_resolved = patch.resolve(strict=True)
    except OSError as exc:
        raise RelayError("patch_not_found", "No matching exported patch for this job") from exc
    if os.path.normcase(str(recorded_resolved)) != os.path.normcase(str(patch_resolved)):
        raise RelayError("patch_not_found", "No matching exported patch for this job")
    return apply_job_patch(store, job_id=job_id, target_cwd=target_cwd)


def action_revert_job(store: JobStore, job_id: str) -> dict[str, Any]:
    _load_job(store, job_id)
    return revert_job(store, job_id=job_id)
