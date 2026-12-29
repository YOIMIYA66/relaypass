"""External reviewer bridge and decision-context packet primitives."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .core import (
    RelayError,
    _severity_of,
    build_prior_review_block,
    extract_blocking_findings,
    extract_findings,
    utc_now,
)
from .hub_store import mechanical_failure_blocks_state
from .mcp_repo_tools import (
    MAX_OUTPUT_BYTES,
    _truncate_utf8,
    _validate_cap,
    redact_secrets,
    repo_diff,
    repo_status,
)
from .store import JobStore

MAX_PACKET_BYTES = 51_200
MAX_DIFF_BYTES = 32_768
_EXTERNAL_VERDICTS = ("PASS", "CHANGES_REQUESTED")
_TERMINAL_JOB_STATES = frozenset({"accepted", "reverted", "cancelled"})
_ADVISORY_SEVERITIES = frozenset({"P3", "LOW"})


def xray_review_id(*, job_id: str, annotation_ids: list[str] | None, summary: str, reviewer: str) -> str:
    selection = sorted(annotation_ids) if annotation_ids is not None else None
    payload = json.dumps([job_id, selection, summary, reviewer], ensure_ascii=False, separators=(",", ":"))
    return "xray-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _require_text(name: str, value: Any) -> str:
    if not isinstance(value, str):
        raise RelayError("invalid_args", f"{name} must be a string")
    return value


def _clean_string_list(name: str, items: Any) -> list[str]:
    if items is None:
        return []
    if not isinstance(items, list):
        raise RelayError("invalid_args", f"{name} must be a list of strings")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise RelayError("invalid_args", f"{name} must contain only strings")
        value = item.strip()
        if value and value not in seen:
            seen.add(value)
            cleaned.append(value)
    return cleaned


def normalize_external_review(
    *,
    verdict: str,
    summary: str = "",
    findings: list[str] | None = None,
    body: str = "",
    must_preserve: list[str] | None = None,
) -> dict[str, Any]:
    """Validate and normalize an external review payload."""
    verdict_text = _require_text("verdict", verdict)
    summary_text = _require_text("summary", summary)
    body_text = _require_text("body", body)
    normalized_verdict = verdict_text.strip().upper()
    if normalized_verdict not in _EXTERNAL_VERDICTS:
        raise RelayError("invalid_args", "verdict must be PASS or CHANGES_REQUESTED")

    explicit_findings = _clean_string_list("findings", findings)
    merged_findings: list[str] = []
    seen: set[str] = set()
    for item in [*explicit_findings, *extract_findings(body_text)]:
        if item not in seen:
            seen.add(item)
            merged_findings.append(item)

    blocking_findings = extract_blocking_findings(merged_findings)
    blocking_set = set(blocking_findings)
    advisory_findings = [item for item in merged_findings if item not in blocking_set]

    if normalized_verdict == "PASS" and blocking_findings:
        raise RelayError(
            "contradictory_review_verdict",
            "Cannot submit PASS verdict while blocking findings (P0/P1/P2) are present",
        )
    if (
        normalized_verdict == "CHANGES_REQUESTED"
        and not summary_text.strip()
        and not merged_findings
        and not body_text.strip()
    ):
        raise RelayError("invalid_args", "CHANGES_REQUESTED requires a summary, findings, or review body")

    clean_must_preserve = _clean_string_list("must_preserve", must_preserve)
    return {
        "verdict": normalized_verdict,
        "summary": summary_text.strip(),
        "findings": merged_findings,
        "blocking_findings": blocking_findings,
        "advisory_findings": advisory_findings,
        "must_preserve": clean_must_preserve,
        "body": body_text.strip(),
    }


def _append_job_event(events_path: Path, event: dict[str, Any]) -> None:
    is_junction = getattr(events_path, "is_junction", None)
    if events_path.is_symlink() or (is_junction is not None and is_junction()):
        return
    try:
        events_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
        with events_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
    except OSError:
        return


def _validate_review_for_apply(review: Any) -> tuple[str, str, list[str], list[str], list[str], list[str]]:
    if not isinstance(review, dict):
        raise RelayError("invalid_args", "review must be a dict")
    verdict = review.get("verdict")
    if verdict not in _EXTERNAL_VERDICTS:
        raise RelayError("invalid_args", "review verdict must be PASS or CHANGES_REQUESTED")
    summary = review.get("summary", "")
    if not isinstance(summary, str):
        raise RelayError("invalid_args", "review summary must be a string")
    findings = review.get("findings")
    blocking_findings = review.get("blocking_findings")
    advisory_findings = review.get("advisory_findings") or []
    must_preserve = review.get("must_preserve") or []
    if not isinstance(findings, list) or not all(isinstance(item, str) for item in findings):
        raise RelayError("invalid_args", "review findings must be a list of strings")
    if not isinstance(blocking_findings, list) or not all(isinstance(item, str) for item in blocking_findings):
        raise RelayError("invalid_args", "review blocking_findings must be a list of strings")
    if not isinstance(advisory_findings, list) or not all(isinstance(item, str) for item in advisory_findings):
        raise RelayError("invalid_args", "review advisory_findings must be a list of strings")
    if not isinstance(must_preserve, list) or not all(isinstance(item, str) for item in must_preserve):
        raise RelayError("invalid_args", "review must_preserve must be a list of strings")
    derived_blocking = extract_blocking_findings(findings)
    merged_blocking = list(dict.fromkeys([*blocking_findings, *derived_blocking]))
    if verdict == "PASS" and merged_blocking:
        raise RelayError(
            "contradictory_review_verdict",
            "Cannot submit PASS verdict while blocking findings (P0/P1/P2) are present",
        )
    return verdict, summary, list(findings), merged_blocking, list(advisory_findings), list(must_preserve)


def apply_external_review_to_job(
    store: JobStore,
    *,
    job_id: str,
    review: dict[str, Any],
    reviewer: str,
    review_id: str | None = None,
) -> dict[str, Any]:
    """Persist a normalized external review onto a non-terminal, non-running job."""
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise RelayError("invalid_args", "reviewer must be a non-empty string")
    if review_id is not None and not isinstance(review_id, str):
        raise RelayError("invalid_args", "review_id must be a string or None")
    verdict, summary, findings, blocking, advisory, must_preserve = _validate_review_for_apply(review)

    job = store.load_job(job_id)
    state = job.get("state")
    external_reviews = job.get("external_reviews")
    if external_reviews is None:
        external_reviews = []
        job["external_reviews"] = external_reviews
    if not isinstance(external_reviews, list):
        raise RelayError("invalid_args", "job external_reviews field is corrupt")
    if review_id is not None:
        for entry in external_reviews:
            if not isinstance(entry, dict) or entry.get("review_id") != review_id:
                continue
            same = (
                entry.get("verdict") == verdict
                and entry.get("reviewer") == reviewer.strip()
                and entry.get("summary") == summary
                and list(entry.get("findings") or []) == list(findings)
                and list(entry.get("blocking_findings") or []) == list(blocking)
                and list(entry.get("must_preserve") or []) == list(must_preserve)
            )
            if not same:
                raise RelayError("review_exists", f"Review {review_id!r} is already recorded with different content")
            return {"job_id": job_id, "job_state": state, "last_review": entry}
    if state in _TERMINAL_JOB_STATES:
        raise RelayError("job_terminal", f"Cannot record external review for terminal job state {state!r}")
    if state == "running":
        raise RelayError("job_running", "Cannot record external review while job is still running")

    preserve_state = mechanical_failure_blocks_state(job)
    reviewed_at = utc_now()
    last_review: dict[str, Any] = {
        "verdict": verdict,
        "summary": summary,
        "findings": list(findings),
        "blocking_findings": list(blocking),
        "advisory_findings": list(advisory),
        "must_preserve": list(must_preserve),
        "reviewer": reviewer.strip(),
        "source": "external",
        "review_id": review_id,
        "reviewed_at": reviewed_at,
    }
    external_reviews.append(dict(last_review))
    job["last_review"] = last_review
    rounds = job.get("rounds")
    job["review_rounds_count"] = len(rounds) if isinstance(rounds, list) else 0
    if not preserve_state:
        job["state"] = "ready_for_final_review" if verdict == "PASS" else "changes_requested"
    job["updated_at"] = utc_now()
    store.save_job(job)

    _append_job_event(
        store.job_dir(job_id) / "events.jsonl",
        {
            "event": "external_review_recorded",
            "job_id": job_id,
            "verdict": verdict,
            "reviewer": last_review["reviewer"],
            "review_id": review_id,
            "blocking_count": len(blocking),
            "ts": utc_now(),
        },
    )
    return {"job_id": job_id, "job_state": job["state"], "last_review": last_review}


def _filter_for_rework(items: list[str]) -> list[str]:
    cleaned = _clean_string_list("blocking_findings", items)
    return [item for item in cleaned if _severity_of(item) not in _ADVISORY_SEVERITIES]


def build_external_rework_prompt(
    *,
    blocking_findings: list[str],
    summary: str = "",
    must_preserve: list[str] | None = None,
    reviewer: str = "external",
) -> str:
    """Build a blocking-only rework prompt with explicit must-preserve invariants."""
    summary_text = _require_text("summary", summary)
    reviewer_text = _require_text("reviewer", reviewer).strip() or "external"
    findings = _filter_for_rework(blocking_findings)
    invariants = _clean_string_list("must_preserve", must_preserve)
    prior_block = build_prior_review_block(findings, fix_summary=summary_text.strip())
    sections = [
        f"[relaypass external rework — reviewer: {reviewer_text}]",
        "An external reviewer requested changes. Address ONLY the blocking defects below before resubmitting.",
        prior_block,
        "## Rework Scope (Blocking-Only)",
        "Fix ONLY the blocking defects above; do NOT spend turns refactoring or addressing non-blocking "
        "P3/LOW advisory suggestions.",
        "Keep the fix minimal and preserve the existing contract; do not weaken tests, gates, or policy checks.",
    ]
    if invariants:
        invariant_lines = "\n".join(f"- {item}" for item in invariants)
        sections.extend(["## Must-Preserve Invariants", invariant_lines])
    return "\n\n".join(sections) + "\n"


def _job_metadata_text(job: dict[str, Any], job_id: str) -> str:
    rounds = job.get("rounds")
    if isinstance(rounds, list):
        rounds_count = len(rounds)
    else:
        raw_count = job.get("rounds_count")
        rounds_count = raw_count if isinstance(raw_count, int) and not isinstance(raw_count, bool) else 0
    metadata = {
        "job_id": job.get("job_id") or job_id,
        "state": job.get("state"),
        "backend": job.get("backend"),
        "rounds_count": rounds_count,
        "last_verify": job.get("last_verify"),
        "last_review": job.get("last_review"),
        "gate_details": job.get("gate_details") or job.get("error"),
    }
    return json.dumps(metadata, indent=2, ensure_ascii=False, sort_keys=True)


def _read_patch_text(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _git_context(cwd: Path) -> tuple[str, str, bool, int, list[str]]:
    try:
        status = repo_status(cwd)
    except RelayError as exc:
        if exc.code == "not_a_git_repo":
            return "", "", False, 0, []
        raise
    status_view = {
        key: status.get(key)
        for key in (
            "branch",
            "head",
            "clean",
            "total_entries",
            "truncated",
            "staged",
            "unstaged",
            "untracked",
            "conflicted",
        )
    }
    status_text = json.dumps(status_view, indent=2, ensure_ascii=False, sort_keys=True)
    diff_result = repo_diff(cwd, max_bytes=MAX_OUTPUT_BYTES, redact=True)
    diff_text = str(diff_result.get("diff") or "")
    redacted_count = int(diff_result.get("redacted_count") or 0)
    redacted_rules = list(diff_result.get("redacted_rules") or [])
    return status_text, diff_text, bool(diff_result.get("truncated")), redacted_count, redacted_rules


def build_decision_context_packet(
    store: JobStore,
    *,
    job_id: str | None = None,
    job: dict[str, Any] | None = None,
    cwd: Path | None = None,
    extra_context: str = "",
    max_packet_bytes: int = MAX_PACKET_BYTES,
    max_diff_bytes: int = MAX_DIFF_BYTES,
) -> dict[str, Any]:
    """Build a bounded, secret-redacted decision context packet and diff excerpt."""
    packet_cap = _validate_cap("max_packet_bytes", max_packet_bytes, MAX_PACKET_BYTES)
    diff_cap = _validate_cap("max_diff_bytes", max_diff_bytes, MAX_DIFF_BYTES)
    extra_text = _require_text("extra_context", extra_context)

    sections: list[str] = []
    raw_diff = ""
    source_diff_truncated = False
    pre_redactions = 0
    pre_rules: list[str] = []
    if job_id is not None:
        job_id_text = _require_text("job_id", job_id)
        loaded_job = job if job is not None else store.load_job(job_id_text)
        sections.extend(["## Job Context", _job_metadata_text(loaded_job, job_id_text)])
        raw_diff = _read_patch_text(store.job_dir(job_id_text) / "changes.patch")
    elif cwd is not None:
        status_text, raw_diff, source_diff_truncated, pre_redactions, pre_rules = _git_context(Path(cwd))
        if status_text:
            sections.extend(["## Repository Status", status_text])
    if extra_text.strip():
        sections.extend(["## Extra Context", extra_text.strip()])

    raw_packet = "\n\n".join(sections)
    redacted_packet, packet_redactions, packet_rules = redact_secrets(raw_packet)
    redacted_diff, diff_redactions, diff_rules = redact_secrets(raw_diff)
    packet_text, packet_truncated, _ = _truncate_utf8(redacted_packet, packet_cap)
    diff_text, diff_truncated, _ = _truncate_utf8(redacted_diff, diff_cap)

    return {
        "context_packet": packet_text,
        "context_truncated": packet_truncated,
        "context_bytes": len(packet_text.encode("utf-8")),
        "diff_excerpt": diff_text,
        "diff_truncated": bool(diff_truncated or source_diff_truncated),
        "diff_bytes": len(diff_text.encode("utf-8")),
        "redactions_count": pre_redactions + packet_redactions + diff_redactions,
        "redacted_rules": sorted(set(pre_rules) | set(packet_rules) | set(diff_rules)),
    }
