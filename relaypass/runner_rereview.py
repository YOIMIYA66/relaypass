"""Pure-stdlib helpers for incremental fix diffs, warm re-review routing, and trailer clarification."""

from __future__ import annotations

import difflib
from pathlib import Path
from typing import Any

from .core import (
    RelayError,
    build_prior_review_block as build_prior_review_block,
    build_rereview_prompt,
    extract_blocking_findings as extract_blocking_findings,
)
from .policy import git_diff_excerpt

build_warm_rereview_prompt = build_rereview_prompt

DEGRADABLE_ERROR_SUFFIXES = (
    "_session_mismatch",
    "_session_invalid",
    "_timeout",
    "_nonzero_exit",
    "_result_invalid",
    "_output_truncated",
    "_model_unavailable",
)
DEGRADABLE_ERROR_CODES = frozenset({"process_spawn_failed"})


def capture_text_files(cwd: Path, rel_paths: list[str], *, max_file_bytes: int = 512_000) -> dict[str, str]:
    """Snapshot existing regular UTF-8 text files inside ``cwd`` as ``{rel_path: text}``."""
    texts: dict[str, str] = {}
    for rel in sorted(set(rel_paths)):
        path = Path(rel)
        if path.is_absolute() or ".." in path.parts:
            continue
        full = cwd / path
        try:
            if full.is_symlink() or not full.is_file() or full.stat().st_size > max_file_bytes:
                continue
            data = full.read_bytes()
        except OSError:
            continue
        if len(data) > max_file_bytes or b"\x00" in data:
            continue
        try:
            texts[rel] = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
    return texts


def build_incremental_fix_diff(
    before_texts: dict[str, str],
    cwd: Path,
    touched_after: list[str],
    *,
    max_chars: int = 14000,
    base_head: str | None = None,
) -> str:
    """Unified diff of only the changes made since ``before_texts`` was captured."""
    paths = sorted(set(before_texts) | set(touched_after))
    after_texts = capture_text_files(cwd, paths)
    chunks: list[str] = []
    for rel in paths:
        if rel in before_texts and rel not in after_texts and (cwd / rel).exists():
            continue
        before = before_texts.get(rel, "")
        after = after_texts.get(rel, "")
        if before == after:
            continue
        chunks.extend(
            difflib.unified_diff(
                before.splitlines(keepends=True),
                after.splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
            )
        )
    diff = "".join(chunks)
    if not diff.strip():
        return git_diff_excerpt(cwd, touched_after, max_chars=max_chars, base_head=base_head)
    return diff[:max_chars]


def build_clarify_trailer_prompt(deny_globs: list[str] | None = None) -> str:
    """One-turn strictly read-only prompt asking only for the final review trailer."""
    deny_txt = f"\n- Strictly forbidden paths (do not read): {', '.join(deny_globs)}" if deny_globs else ""
    return (
        "[relaypass review clarification — strictly read-only]\n\n"
        "Your previous review response did not end with a valid `REVIEW_VERDICT:` trailer. "
        "Without re-auditing, without editing, creating, or deleting any file, and without running any git command, "
        "reply with ONLY the final verdict trailer for the review you just completed, based solely on the findings "
        "you already reported:"
        f"{deny_txt}\n\n"
        "REVIEW_VERDICT: PASS | FAIL | NEED_INPUT | BLOCKED\n"
        "REVIEW_SUMMARY: <concise 1-3 line verdict summary>\n"
        "RELAY_QUESTION: <required only if NEED_INPUT>\n"
        "RELAY_REASON: <required only if BLOCKED>\n"
    )


def is_warm_resume_degradable_error(exc: RelayError) -> bool:
    """True only for recoverable/session-mismatch errors; policy, downgrade, tool-leak, and cancel errors are final."""
    return exc.code in DEGRADABLE_ERROR_CODES or exc.code.endswith(DEGRADABLE_ERROR_SUFFIXES)


def _review_report_text(record: dict[str, Any]) -> str:
    path = record.get("response_path")
    if path and Path(path).is_file():
        return Path(path).read_text(encoding="utf-8", errors="replace")
    return ""


def find_resumable_review_session(
    job: dict[str, Any], *, backend: str, model: str, effort: str | None
) -> tuple[str | None, str]:
    """Most recent review round matching (backend, model, effort) with a native session, plus its report text."""
    latest_report = ""
    for record in reversed(job.get("rounds") or []):
        if record.get("kind") != "review":
            continue
        report = _review_report_text(record)
        if not latest_report:
            latest_report = report
        sid = record.get("native_session_id")
        if (
            record.get("backend") == backend
            and record.get("model") == model
            and record.get("effort") == effort
            and isinstance(sid, str)
            and sid.strip()
        ):
            return sid, report
    return None, latest_report
