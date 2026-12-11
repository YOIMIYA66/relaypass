"""Core data models, errors, and bidirectional response-trailer parsing."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

ROLES = ("worker", "reviewer", "readonly")
RELAY_STATUSES = ("DONE", "NEED_INPUT", "BLOCKED")
REVIEW_VERDICTS = ("PASS", "FAIL", "NEED_INPUT", "BLOCKED")

DEFAULT_MAX_CONCURRENT = 4
DEFAULT_TIMEOUT_SECONDS = 900


class RelayError(Exception):
    """Structured error raised for policy, adapter, transport, or validation failures."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class ParsedTurn:
    status: str  # DONE | NEED_INPUT | BLOCKED (worker/readonly) or PASS | FAIL | NEED_INPUT | BLOCKED (reviewer)
    summary: str = ""
    question: str = ""
    reason: str = ""
    inferred: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RoundResult:
    backend: str
    model: str
    effort: str | None
    role: str
    native_session_id: str | None
    response_text: str
    exit_code: int
    duration_ms: int
    credits: float | None = None
    cost_usd: float | None = None
    num_turns: int | None = None
    native_model_keys: list[str] = field(default_factory=list)
    verified_effort: str | None = None
    transcript_path: str | None = None
    warnings: list[str] = field(default_factory=list)
    raw_meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_FIELD_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*|`)?(RELAY_STATUS|REVIEW_VERDICT|RELAY_SUMMARY|REVIEW_SUMMARY|RELAY_QUESTION|RELAY_REASON)(?:\*\*|`)?\s*[:：]\s*(.*?)\s*$",
    re.IGNORECASE,
)
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HORIZONTAL_RULE_RE = re.compile(r"^\s{0,3}(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})$")


def _clean_token(val: str) -> str:
    s = val.strip().strip("*`\"'").strip()
    if "|" in s:
        return ""
    tokens = s.split()
    if not tokens:
        return ""
    if len(tokens) > 1 and tokens[1].strip("*`\"'").upper().rstrip(".,;:") in set(RELAY_STATUSES) | set(REVIEW_VERDICTS):
        return ""
    return tokens[0].upper().rstrip(".,;:")


def parse_turn_response(text: str, *, role: str) -> ParsedTurn:
    """Parse structured fields only from the final contiguous, unfenced trailer block.

    Reviewer verdicts fail closed: if no explicit PASS/FAIL/NEED_INPUT/BLOCKED trailer is found,
    the verdict defaults to FAIL with `inferred=True` so missing review evidence never auto-passes.
    """
    visible_lines: list[str | None] = []
    fence_char = ""
    fence_len = 0
    for line in (text or "").splitlines():
        fm = _FENCE_RE.match(line)
        if fm:
            run = fm.group(1)
            if not fence_char:
                fence_char, fence_len = run[0], len(run)
                visible_lines.append(None)
                continue
            if run[0] == fence_char and len(run) >= fence_len and not line.strip().strip(run[0]):
                fence_char, fence_len = "", 0
                visible_lines.append(None)
                continue
        if fence_char:
            visible_lines.append(None)
        else:
            visible_lines.append(line)

    end = len(visible_lines)
    while end:
        last = visible_lines[end - 1]
        if last is None or (last.strip() and not _HORIZONTAL_RULE_RE.match(last)):
            break
        end -= 1
    trailer: list[tuple[str, str]] = []
    for i in range(end - 1, -1, -1):
        candidate = visible_lines[i]
        m = _FIELD_RE.match(candidate) if candidate is not None else None
        if not m:
            break
        trailer.append((m.group(1).upper(), m.group(2).strip().strip("`")))
    trailer.reverse()

    found = {key: raw for key, raw in trailer}
    summary = found.get("REVIEW_SUMMARY") or found.get("RELAY_SUMMARY") or ""
    question = found.get("RELAY_QUESTION") or ""
    reason = found.get("RELAY_REASON") or ""

    if role == "reviewer":
        verdicts = [(key, _clean_token(raw)) for key, raw in trailer if key in ("REVIEW_VERDICT", "RELAY_STATUS")]
        if len({token for _, token in verdicts}) > 1:
            return ParsedTurn(
                status="FAIL",
                summary=summary,
                question=question,
                reason="conflicting_review_verdict_trailer",
                inferred=True,
            )
        if verdicts and verdicts[-1][1] in REVIEW_VERDICTS:
            return ParsedTurn(
                status=verdicts[-1][1], summary=summary, question=question, reason=reason, inferred=False
            )
        return ParsedTurn(
            status="FAIL",
            summary=summary or "Reviewer omitted an explicit REVIEW_VERDICT trailer (fail-closed).",
            question=question,
            reason=reason or "missing_review_verdict_trailer",
            inferred=True,
        )

    raw_s = found.get("RELAY_STATUS")
    if raw_s:
        tok = _clean_token(raw_s)
        if tok in RELAY_STATUSES:
            return ParsedTurn(status=tok, summary=summary, question=question, reason=reason, inferred=False)
    return ParsedTurn(
        status="DONE",
        summary=summary,
        question=question,
        reason=reason,
        inferred=True,
    )


def build_worker_prompt(
    brief: str,
    *,
    allow_globs: list[str],
    deny_globs: list[str],
    forbid_commit: bool,
    audit_logs: list[str],
    round_index: int,
    is_reply: bool = False,
) -> str:
    """Wrap a coordinator brief with clear safety boundaries and the bidirectional status contract."""
    if is_reply:
        return (
            f"[relaypass round {round_index} — coordinator reply]\n\n"
            f"{brief.strip()}\n\n"
            "---\n"
            "Keep all previous file-scope and no-commit rules. Do NOT run `git push`. End your response with:\n"
            "RELAY_STATUS: DONE | NEED_INPUT | BLOCKED\n"
            "RELAY_SUMMARY: <concise 1-3 line summary>\n"
            "(Add RELAY_QUESTION: <question> only when NEED_INPUT; add RELAY_REASON: <reason> only when BLOCKED.)\n"
        )

    rules = [
        "- Follow the task brief strictly; do not expand scope.",
        "- Prefer small, incremental file edits over giant single-turn writes so tool calls stay reliable and avoid model output-token truncation.",
    ]
    if allow_globs:
        rules.append(f"- Allowed file modifications (globs): {', '.join(allow_globs)}. Do NOT modify or create files outside this allowlist.")
    if deny_globs:
        rules.append(f"- Strictly forbidden paths (do not read or modify): {', '.join(deny_globs)}.")
    if audit_logs:
        rules.append(f"- Protected audit logs that must remain untouched: {', '.join(audit_logs)}.")
    if forbid_commit:
        rules.append("- Do NOT run `git commit`, `git reset --hard`, or rewrite git history. Leave changes in the working tree for review.")
    rules.append("- Do NOT run `git push`; remote mutations are unobservable by local HEAD gates.")
    rules.append(
        "- If you hit genuine ambiguity or need coordinator guidance mid-task, do NOT guess: stop cleanly with "
        "`RELAY_STATUS: NEED_INPUT` and ask a concise question in `RELAY_QUESTION:` so the coordinator can reply in this same session."
    )
    rules.append(
        "- If you hit a hard gate (e.g. destructive change, protected test data, budget/spending, unresolvable conflict), stop with "
        "`RELAY_STATUS: BLOCKED` and explain in `RELAY_REASON:`."
    )
    rules_txt = "\n".join(rules)
    return (
        f"[relaypass round {round_index} — worker assignment]\n\n"
        f"{brief.strip()}\n\n"
        "---\n"
        "## Execution Rules (Enforced by Mechanical Gate)\n"
        f"{rules_txt}\n\n"
        "## Required Response Trailer\n"
        "End your final message with these exact lines:\n"
        "RELAY_STATUS: DONE | NEED_INPUT | BLOCKED\n"
        "RELAY_SUMMARY: <concise 1-3 line summary of changes and verification>\n"
        "RELAY_QUESTION: <required only if NEED_INPUT>\n"
        "RELAY_REASON: <required only if BLOCKED>\n"
    )


def _fence_block(text: str, lang: str = "") -> str:
    # Fence must be longer than any backtick run inside so embedded ``` cannot break out.
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}\n{text}\n{fence}"


def build_reviewer_prompt(
    brief: str,
    *,
    worker_report: str,
    changed_files: list[str],
    diff_excerpt: str,
    verify_cmds: list[str],
    deny_globs: list[str],
    round_index: int,
) -> str:
    """Build a fresh, zero-context independent review prompt (strictly read-only)."""
    files_txt = "\n".join(f"- {f}" for f in changed_files) if changed_files else "(no tracked/untracked changes)"
    verify_txt = (
        "\n".join(f"- `{c}`" for c in verify_cmds)
        if verify_cmds
        else "(run any relevant focused verification commands mentioned in the brief)"
    )
    deny_txt = f"\n- Strictly forbidden paths (do not read): {', '.join(deny_globs)}" if deny_globs else ""
    report_block = _fence_block(worker_report.strip()[:8000])
    diff_block = _fence_block(diff_excerpt[:14000], "diff")
    return (
        f"[relaypass review round {round_index} — independent read-only review]\n\n"
        "You are an independent reviewer starting with zero prior conversation context. "
        "Do NOT edit, create, or delete any files and do NOT run git commit/checkout/reset.\n"
        f"{deny_txt}\n\n"
        "## Original Task Brief\n"
        f"{brief.strip()}\n\n"
        "## Worker Summary / Report\n"
        f"{report_block}\n\n"
        "## Files Touched by Worker\n"
        f"{files_txt}\n\n"
        "## Diff Excerpt (inspect full files directly as needed)\n"
        f"{diff_block}\n\n"
        "## Verification Commands to Independently Check\n"
        f"{verify_txt}\n\n"
        "## Required Review Format\n"
        "List every real issue ranked as P0 / P1 / P2 with `file:line` evidence (omit speculation). "
        "PASS only when there are zero P0 and zero P1 issues and acceptance criteria are verified. "
        "End your final message with these exact lines:\n"
        "REVIEW_VERDICT: PASS | FAIL | NEED_INPUT | BLOCKED\n"
        "REVIEW_SUMMARY: <concise 1-3 line verdict summary>\n"
        "RELAY_QUESTION: <required only if NEED_INPUT>\n"
        "RELAY_REASON: <required only if BLOCKED>\n"
    )
