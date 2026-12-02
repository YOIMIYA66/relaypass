"""Command-line interface for agent-relay.

Exit codes:
  0 - Success / ready (`completed`, `awaiting_review`, `ready_for_final_review`, `accepted`, `cancelled`, queries)
  1 - Runtime, validation, adapter, or concurrency error (`RelayError`)
  2 - `need_input` (delegated agent asked a question; coordinator should call `reply` or `cycle --resume-job`)
  3 - `blocked` (hard gate reached; stop and escalate to the user)
  4 - `review_failed` (independent reviewer returned FAIL after auto-fix budget)
  5 - `gate_failed` (mechanical safety gate violation: scope/deny/commit/audit-log/reviewer-edit)
  6 - `verify_failed` (local `--enforce-verify` command failed after auto-fix budget; reviewer skipped)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .core import DEFAULT_MAX_CONCURRENT, DEFAULT_TIMEOUT_SECONDS, RelayError
from .runner import (
    accept_job,
    cancel_job,
    list_jobs_summary,
    probe_backends,
    reply_job,
    review_job,
    run_cycle,
    show_status,
    start_job,
)
from .store import JobStore

STATE_EXIT_CODES: dict[str, int] = {
    "need_input": 2,
    "blocked": 3,
    "review_failed": 4,
    "gate_failed": 5,
    "verify_failed": 6,
}


def _read_text_arg(inline: str | None, file_path: str | None, label: str) -> str | None:
    if inline and file_path:
        raise RelayError("conflicting_args", f"Specify either --{label} or --{label}-file, not both")
    if file_path:
        p = Path(file_path)
        if not p.is_file():
            raise RelayError("file_not_found", f"--{label}-file not found: {p}")
        return p.read_text(encoding="utf-8")
    return inline


def _add_common_store_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--state-dir", type=Path, default=None, help="Override state/artifact directory")
    p.add_argument(
        "--max-concurrent",
        type=int,
        default=DEFAULT_MAX_CONCURRENT,
        help=f"Maximum bounded parallel active delegated jobs (default: {DEFAULT_MAX_CONCURRENT})",
    )
    p.add_argument("--pretty", action="store_true", help="Pretty-print JSON output (default: compact indented JSON)")
    p.add_argument("-q", "--quiet", action="store_true", help="Suppress stderr progress updates (stdout stays JSON)")


def _add_policy_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--allow", action="append", default=[], help="Allowed file glob for worker edits (repeatable)")
    p.add_argument("--deny", action="append", default=[], help="Forbidden path glob (repeatable)")
    p.add_argument(
        "--audit-log-unchanged",
        action="append",
        default=[],
        help="Protected audit-log relative path whose SHA-256 must not change (repeatable)",
    )
    p.add_argument(
        "--verify-cmd",
        action="append",
        default=[],
        help="Verification command suggested to the reviewer (and run locally when --enforce-verify is set)",
    )
    p.add_argument(
        "--allow-commit",
        action="store_true",
        help="Allow git HEAD to advance during worker execution (default: forbidden)",
    )
    p.add_argument(
        "--allow-opaque",
        action="store_true",
        help="Allow opaque/black-box model aliases such as Qoder Ultimate/Auto/Sonus",
    )
    p.add_argument(
        "--allow-non-git",
        action="store_true",
        help="Opt out of fail-closed git requirement when running in a non-git directory",
    )
    p.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Per-round timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS})",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-relay",
        description="Vendor-neutral multi-agent CLI delegation and bidirectional review relay.",
    )
    parser.add_argument("--version", action="version", version=f"agent-relay {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # probe
    p_probe = sub.add_parser("probe", help="Inspect installed official CLI backends")
    p_probe.add_argument("--backend", action="append", default=[], help="Specific backend(s) to probe")
    p_probe.add_argument("--binary", default=None, help="Explicit binary path (valid with single --backend)")

    # start
    p_start = sub.add_parser("start", help="Start a delegated worker or readonly job")
    _add_common_store_args(p_start)
    _add_policy_args(p_start)
    p_start.add_argument("--cwd", type=Path, required=True, help="Target workspace directory")
    p_start.add_argument("--backend", default="qoder", help="Backend CLI (qoder|codex|claude|copilot|fake)")
    p_start.add_argument("--role", choices=("worker", "readonly"), default="worker")
    p_start.add_argument("--model", default=None, help="Explicit model name")
    p_start.add_argument("--effort", default=None, help="Reasoning effort (e.g. high, xhigh)")
    p_start.add_argument("--job-id", default=None, help="Optional custom job ID")
    p_start.add_argument("--brief", default=None, help="Inline task brief")
    p_start.add_argument("--brief-file", default=None, help="Path to UTF-8 task brief file")
    p_start.add_argument("--binary", default=None, help="Explicit backend executable path")

    # reply
    p_reply = sub.add_parser("reply", help="Reply to an existing job in its exact native session")
    _add_common_store_args(p_reply)
    p_reply.add_argument("job_id", help="Job ID to continue")
    p_reply.add_argument("--message", default=None, help="Inline coordinator reply")
    p_reply.add_argument("--message-file", default=None, help="Path to UTF-8 reply message file")
    p_reply.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    p_reply.add_argument("--binary", default=None, help="Explicit backend executable path")

    # review
    p_rev = sub.add_parser("review", help="Run a fresh read-only independent reviewer over a job's diff")
    _add_common_store_args(p_rev)
    p_rev.add_argument("job_id", help="Job ID to review")
    p_rev.add_argument("--backend", default=None, help="Reviewer backend (defaults to job's backend)")
    p_rev.add_argument("--model", default=None, help="Reviewer model (e.g. Kimi-K3.1-Pro)")
    p_rev.add_argument("--effort", default=None, help="Reviewer reasoning effort")
    p_rev.add_argument("--verify-cmd", action="append", default=None, help="Override verification commands")
    p_rev.add_argument("--allow-opaque", action="store_true")
    p_rev.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    p_rev.add_argument("--binary", default=None, help="Explicit reviewer executable path")

    # cycle
    p_cyc = sub.add_parser(
        "cycle",
        help="Run Worker -> Mechanical Gate -> Independent Reviewer -> Auto-Fix -> Final Review handoff",
    )
    _add_common_store_args(p_cyc)
    _add_policy_args(p_cyc)
    p_cyc.add_argument("--cwd", type=Path, default=None, help="Target workspace directory (for fresh job)")
    p_cyc.add_argument("--brief", default=None, help="Inline task brief (for fresh job)")
    p_cyc.add_argument("--brief-file", default=None, help="Path to UTF-8 task brief file (for fresh job)")
    p_cyc.add_argument("--resume-job", default=None, help="Resume an existing NEED_INPUT job and continue cycle")
    p_cyc.add_argument("--message", default=None, help="Inline reply message when using --resume-job")
    p_cyc.add_argument("--message-file", default=None, help="Path to UTF-8 reply file when using --resume-job")
    p_cyc.add_argument("--backend", default="qoder", help="Worker backend (default: qoder)")
    p_cyc.add_argument("--model", default=None, help="Worker model (default for qoder: GLM-5.4)")
    p_cyc.add_argument("--effort", default=None, help="Worker reasoning effort")
    p_cyc.add_argument("--reviewer-backend", default=None, help="Reviewer backend (defaults to worker backend)")
    p_cyc.add_argument("--reviewer-model", default=None, help="Reviewer model (default for qoder: Kimi-K3.1-Pro)")
    p_cyc.add_argument("--reviewer-effort", default=None, help="Reviewer reasoning effort")
    p_cyc.add_argument("--job-id", default=None, help="Optional custom job ID")
    p_cyc.add_argument(
        "--enforce-verify",
        action="store_true",
        help="Run --verify-cmd locally after worker finishes; auto-fix or exit 6 before invoking reviewer",
    )
    p_cyc.add_argument("--max-fix-rounds", type=int, default=1, help="Auto-fix iterations on verify/review FAIL (default: 1)")
    p_cyc.add_argument("--worker-binary", default=None)
    p_cyc.add_argument("--reviewer-binary", default=None)

    # status
    p_st = sub.add_parser("status", help="Inspect full job state and round artifacts")
    _add_common_store_args(p_st)
    p_st.add_argument("job_id")

    # jobs
    p_jobs = sub.add_parser("jobs", help="List recent jobs and active parallel slots")
    _add_common_store_args(p_jobs)
    p_jobs.add_argument("--limit", type=int, default=30)

    # accept
    p_acc = sub.add_parser("accept", help="Mark a job accepted after Coordinator 2nd review & commit")
    _add_common_store_args(p_acc)
    p_acc.add_argument("job_id")
    p_acc.add_argument("--note", default="")

    # cancel
    p_can = sub.add_parser("cancel", help="Cancel a job and release any active slot")
    _add_common_store_args(p_can)
    p_can.add_argument("job_id")
    p_can.add_argument("--reason", default="")

    return parser


def _emit(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "probe":
            bins = {args.backend[0]: args.binary} if (args.binary and len(args.backend) == 1) else None
            out = probe_backends(args.backend or None, binaries=bins)
            _emit(out)
            return 0

        store = JobStore(args.state_dir, max_concurrent=args.max_concurrent)

        if args.command == "start":
            brief = _read_text_arg(args.brief, args.brief_file, "brief") or ""
            out = start_job(
                store,
                cwd=args.cwd,
                brief=brief,
                backend=args.backend,
                role=args.role,
                model=args.model,
                effort=args.effort,
                job_id=args.job_id,
                allow_globs=args.allow,
                deny_globs=args.deny,
                audit_logs=args.audit_log_unchanged,
                verify_cmds=args.verify_cmd,
                forbid_commit=not args.allow_commit,
                allow_opaque=args.allow_opaque,
                allow_non_git=args.allow_non_git,
                quiet=args.quiet,
                timeout=args.timeout,
                binary=args.binary,
            )
        elif args.command == "reply":
            msg = _read_text_arg(args.message, args.message_file, "message") or ""
            out = reply_job(
                store,
                job_id=args.job_id,
                message=msg,
                quiet=args.quiet,
                timeout=args.timeout,
                binary=args.binary,
            )
        elif args.command == "review":
            out = review_job(
                store,
                job_id=args.job_id,
                reviewer_backend=args.backend,
                reviewer_model=args.model,
                reviewer_effort=args.effort,
                verify_cmds=args.verify_cmd,
                allow_opaque=args.allow_opaque,
                quiet=args.quiet,
                timeout=args.timeout,
                binary=args.binary,
            )
        elif args.command == "cycle":
            brief = _read_text_arg(args.brief, args.brief_file, "brief")
            msg = _read_text_arg(args.message, args.message_file, "message")
            out = run_cycle(
                store,
                cwd=args.cwd,
                brief=brief,
                resume_job_id=args.resume_job,
                reply_message=msg,
                backend=args.backend,
                model=args.model,
                effort=args.effort,
                reviewer_backend=args.reviewer_backend,
                reviewer_model=args.reviewer_model,
                reviewer_effort=args.reviewer_effort,
                job_id=args.job_id,
                allow_globs=args.allow,
                deny_globs=args.deny,
                audit_logs=args.audit_log_unchanged,
                verify_cmds=args.verify_cmd,
                forbid_commit=not args.allow_commit,
                allow_opaque=args.allow_opaque,
                allow_non_git=args.allow_non_git,
                enforce_verify=args.enforce_verify,
                quiet=args.quiet,
                max_fix_rounds=args.max_fix_rounds,
                timeout=args.timeout,
                worker_binary=args.worker_binary,
                reviewer_binary=args.reviewer_binary,
            )
        elif args.command == "status":
            out = show_status(store, job_id=args.job_id)
        elif args.command == "jobs":
            out = list_jobs_summary(store, limit=args.limit)
        elif args.command == "accept":
            out = accept_job(store, job_id=args.job_id, note=args.note)
        elif args.command == "cancel":
            out = cancel_job(store, job_id=args.job_id, reason=args.reason)
        else:
            raise RelayError("unknown_command", f"Unsupported command: {args.command}")

        _emit(out)
        return STATE_EXIT_CODES.get(str(out.get("state") or ""), 0)

    except RelayError as exc:
        _emit({"error": exc.to_dict()})
        return 1
    except Exception as exc:  # pragma: no cover - defensive top-level boundary
        _emit({"error": {"code": "unexpected_error", "message": str(exc)}})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
