"""Command-line interface for relaypass.

Exit codes:
  0 - Success / ready (`completed`, `awaiting_review`, `ready_for_final_review`, `accepted`, `cancelled`, `reverted`, queries)
  1 - Runtime, validation, adapter, config, or concurrency error (`RelayError`)
  2 - `need_input` (delegated agent asked a question; the caller should `reply` or `cycle --resume-job`)
  3 - `blocked` (hard gate reached; stop and escalate to the user)
  4 - `review_failed` (independent reviewer returned FAIL after auto-fix budget)
  5 - `gate_failed` (mechanical safety gate violation: scope/deny/commit/audit-log/non-git/reviewer-edit)
  5 - `revert_incomplete` (one or more touched files could not be reverted safely)
  6 - `verify_failed` (verification exhausted auto-fix) or `budget_exceeded` (credit/cost circuit breaker)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, NoReturn

from . import __version__
from .adapters import list_backends
from .apply import apply_job_patch, check_patch_overlaps
from .config import merge_cli_overrides, resolve_config
from .core import DEFAULT_MAX_CONCURRENT, DEFAULT_TIMEOUT_SECONDS, RelayError
from .doctor import run_doctor
from .probe_cache import probe_backends_cached
from .prune import prune_jobs
from .runner import (
    accept_job,
    cancel_job,
    list_jobs_summary,
    probe_backends,
    reply_job,
    revert_job,
    review_job,
    run_cycle,
    show_status,
    start_job,
)
from .store import JobStore, default_state_dir

STATE_EXIT_CODES: dict[str, int] = {
    "need_input": 2,
    "blocked": 3,
    "review_failed": 4,
    "gate_failed": 5,
    "revert_incomplete": 5,
    "verify_failed": 6,
    "budget_exceeded": 6,
}


class _RelayArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse's default sys.exit(2) would collide with the need_input exit code.
        raise RelayError("invalid_args", message)


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be an integer >= 1")
    return number


def _non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be an integer >= 0")
    return number


def _read_text_arg(inline: str | None, file_path: str | None, label: str) -> str | None:
    if inline and file_path:
        raise RelayError("conflicting_args", f"Specify either --{label} or --{label}-file, not both")
    if file_path:
        p = Path(file_path)
        if not p.is_file():
            raise RelayError("file_not_found", f"--{label}-file not found: {p}")
        return p.read_text(encoding="utf-8-sig")
    return inline


def _add_common_store_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--state-dir", type=Path, default=None, help="Override state/artifact directory")
    p.add_argument(
        "--max-concurrent",
        type=_positive_int,
        default=None,
        help=f"Maximum bounded parallel active delegated jobs (default: {DEFAULT_MAX_CONCURRENT})",
    )
    p.add_argument("--config", type=Path, default=None, help="Explicit .relaypass.toml config file path")
    p.add_argument("--profile", default=None, help="Named profile from .relaypass.toml or ~/.config/relaypass/config.toml")
    p.add_argument(
        "--pretty",
        action="store_true",
        help="Pretty-print indented JSON output (default: compact single-line JSON)",
    )
    p.add_argument("-q", "--quiet", action="store_true", default=None, help="Suppress stderr progress updates")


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
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Allow git HEAD to advance during worker execution (default: forbidden)",
    )
    p.add_argument(
        "--allow-opaque",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Allow opaque/black-box model tier aliases instead of an explicit concrete model",
    )
    p.add_argument(
        "--allow-non-git",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Opt out of fail-closed git requirement when running in a non-git directory",
    )
    p.add_argument(
        "--worktree",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Run worker + gates + reviewer inside an isolated git worktree and export changes.patch",
    )
    p.add_argument(
        "--timeout",
        type=_positive_int,
        default=None,
        help=f"Per-round timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS})",
    )
    p.add_argument(
        "--max-output-tokens",
        type=_positive_int,
        default=None,
        help="Optional per-round model output-token budget passed through to backends that support it",
    )
    p.add_argument(
        "--max-model-request-retries",
        type=_non_negative_int,
        default=None,
        help="Optional model-request retry limit passed through to backends that support it",
    )


def _add_probe_parser(sub: Any, backend_names: str) -> None:
    p_probe = sub.add_parser("probe", help="Inspect installed official CLI backends")
    p_probe.add_argument(
        "--backend", action="append", default=[], help=f"Specific backend(s) to probe ({backend_names})"
    )
    p_probe.add_argument("--binary", default=None, help="Explicit binary path (valid with single --backend)")
    p_probe.add_argument("--state-dir", type=Path, default=None, help="Override state/artifact directory")
    p_probe.add_argument(
        "--no-cache", action="store_true", default=False, help="Bypass probe binary-fingerprint cache and probe live"
    )
    p_probe.add_argument("--pretty", action="store_true", help="Pretty-print indented JSON output (default: compact single-line JSON)")


def _add_doctor_parser(sub: Any) -> None:
    p_doctor = sub.add_parser("doctor", help="Diagnose runtime, Git, state, and backend readiness")
    _add_common_store_args(p_doctor)
    p_doctor.add_argument("--cwd", type=Path, default=None, help="Directory to inspect for Git readiness")
    p_doctor.add_argument("--backend", action="append", default=None, help="Specific backend(s) to probe (repeatable)")
    p_doctor.add_argument(
        "--no-cache", action="store_true", default=False, help="Bypass probe binary-fingerprint cache and probe live"
    )


def _add_prune_parser(sub: Any) -> None:
    p_prune = sub.add_parser("prune", help="Delete old, provably idle job directories (fail-closed garbage collection)")
    _add_common_store_args(p_prune)
    p_prune.add_argument("--keep-last", type=int, default=None, help="Keep the newest N prunable jobs")
    p_prune.add_argument(
        "--older-than-days",
        "--max-age-days",
        type=float,
        default=None,
        help="Also prune jobs older than this many days",
    )
    p_prune.add_argument("--dry-run", action="store_true", help="Report what would be deleted without deleting anything")


def _add_cycle_control_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--max-fix-rounds", type=_non_negative_int, default=None, help="Auto-fix iterations on verify/review FAIL (default: 1)")
    p.add_argument("--worker-binary", default=None)
    p.add_argument("--reviewer-binary", default=None)
    p.add_argument("--max-credits", type=float, default=None, help="Stop before another round at this credit total")
    p.add_argument("--max-cost-usd", type=float, default=None, help="Stop before another round at this USD cost")


def _add_apply_parser(sub: Any) -> None:
    p_apply = sub.add_parser("apply", help="Check or apply a job patch, or detect touched-file overlaps")
    _add_common_store_args(p_apply)
    p_apply.add_argument("job_ids", nargs="+", metavar="JOB_ID")
    p_apply.add_argument("--target-cwd", type=Path, default=None, help="Override the git work-tree destination")
    p_apply.add_argument("--check", action="store_true", help="Dry-run the patch without modifying the target")
    p_apply.add_argument("--no-3way", dest="three_way", action="store_false", default=True)
    p_apply.add_argument("--accept", action="store_true", help="Accept the job and remove its worktree after applying")
    p_apply.add_argument(
        "--check-overlaps", action="store_true", help="Report files touched by two or more of the listed jobs"
    )


def _resolve_store(args: argparse.Namespace) -> tuple[JobStore, dict[str, Any]]:
    """Resolve layered config, then build the state-dir store every non-probe/config command shares."""
    eff = resolve_config(
        cwd=getattr(args, "cwd", None),
        profile=getattr(args, "profile", None),
        config_path=getattr(args, "config", None),
    )["resolved"]
    state_dir = args.state_dir or (Path(eff["state_dir"]).expanduser() if eff.get("state_dir") else None)
    max_concurrent = args.max_concurrent if args.max_concurrent is not None else int(eff["max_concurrent"])
    return JobStore(state_dir, max_concurrent=max_concurrent), eff


def build_parser() -> argparse.ArgumentParser:
    backend_names = "|".join(list_backends())
    parser = _RelayArgumentParser(
        prog="relaypass",
        description="Cross-platform multi-agent CLI collaboration, handoff, and mechanical safety gate relay.",
    )
    parser.add_argument("--version", action="version", version=f"relaypass {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_RelayArgumentParser)

    _add_probe_parser(sub, backend_names)

    # config
    p_cfg = sub.add_parser("config", help="Inspect resolved .relaypass.toml and global config profiles")
    cfg_sub = p_cfg.add_subparsers(dest="config_command", required=True, parser_class=_RelayArgumentParser)
    p_cfg_show = cfg_sub.add_parser("show", help="Show loaded config files, available profiles, and merged values")
    p_cfg_show.add_argument("--cwd", type=Path, default=None, help="Repository directory to check for .relaypass.toml")
    p_cfg_show.add_argument("--config", type=Path, default=None, help="Explicit TOML config path")
    p_cfg_show.add_argument("--profile", default=None, help="Profile name to resolve")
    p_cfg_show.add_argument("--pretty", action="store_true", help="Pretty-print indented JSON output (default: compact single-line JSON)")

    # start
    p_start = sub.add_parser("start", help="Start a delegated worker or readonly job")
    _add_common_store_args(p_start)
    _add_policy_args(p_start)
    p_start.add_argument("--cwd", type=Path, required=True, help="Target workspace directory")
    p_start.add_argument("--backend", default=None, help=f"Backend CLI ({backend_names})")
    p_start.add_argument("--role", choices=("worker", "readonly"), default="worker")
    p_start.add_argument("--model", default=None, help="Explicit model name")
    p_start.add_argument("--effort", default=None, help="Reasoning effort (passed through to the backend)")
    p_start.add_argument("--job-id", default=None, help="Optional custom job ID")
    p_start.add_argument("--brief", default=None, help="Inline task brief")
    p_start.add_argument("--brief-file", default=None, help="Path to UTF-8 task brief file")
    p_start.add_argument("--binary", default=None, help="Explicit backend executable path")

    # reply
    p_reply = sub.add_parser("reply", help="Reply to an existing job in its exact native session")
    _add_common_store_args(p_reply)
    p_reply.add_argument("job_id", help="Job ID to continue")
    p_reply.add_argument("--message", default=None, help="Inline reply message")
    p_reply.add_argument("--message-file", default=None, help="Path to UTF-8 reply message file")
    p_reply.add_argument("--timeout", type=_positive_int, default=None)
    p_reply.add_argument("--binary", default=None, help="Explicit backend executable path")

    # review
    p_rev = sub.add_parser("review", help="Run a fresh read-only independent reviewer over a job's diff")
    _add_common_store_args(p_rev)
    p_rev.add_argument("job_id", help="Job ID to review")
    p_rev.add_argument(
        "--backend", default=None, help=f"Reviewer backend ({backend_names}; defaults to job's backend)"
    )
    p_rev.add_argument("--model", default=None, help="Reviewer model")
    p_rev.add_argument("--effort", default=None, help="Reviewer reasoning effort")
    p_rev.add_argument("--verify-cmd", action="append", default=None, help="Override verification commands")
    p_rev.add_argument("--allow-opaque", action=argparse.BooleanOptionalAction, default=None)
    p_rev.add_argument("--timeout", type=_positive_int, default=None)
    p_rev.add_argument("--binary", default=None, help="Explicit reviewer executable path")

    # cycle
    p_cyc = sub.add_parser(
        "cycle",
        help="Run automated Worker -> Mechanical Gate -> [Verify Gate] -> [Optional Reviewer] -> Auto-Fix loop",
    )
    _add_common_store_args(p_cyc)
    _add_policy_args(p_cyc)
    p_cyc.add_argument("--cwd", type=Path, default=None, help="Target workspace directory (for fresh job)")
    p_cyc.add_argument("--brief", default=None, help="Inline task brief (for fresh job)")
    p_cyc.add_argument("--brief-file", default=None, help="Path to UTF-8 task brief file (for fresh job)")
    p_cyc.add_argument("--resume-job", default=None, help="Resume an existing NEED_INPUT job and continue cycle")
    p_cyc.add_argument("--message", default=None, help="Inline reply message when using --resume-job")
    p_cyc.add_argument("--message-file", default=None, help="Path to UTF-8 reply file when using --resume-job")
    p_cyc.add_argument("--backend", default=None, help=f"Worker backend ({backend_names})")
    p_cyc.add_argument("--model", default=None, help="Worker model")
    p_cyc.add_argument("--effort", default=None, help="Worker reasoning effort")
    p_cyc.add_argument(
        "--reviewer-backend",
        default=None,
        help=f"Reviewer backend ({backend_names}; defaults to worker backend)",
    )
    p_cyc.add_argument("--reviewer-model", default=None, help="Reviewer model")
    p_cyc.add_argument("--reviewer-effort", default=None, help="Reviewer reasoning effort")
    p_cyc.add_argument("--job-id", default=None, help="Optional custom job ID")
    p_cyc.add_argument(
        "--enforce-verify",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Run --verify-cmd locally after worker finishes; auto-fix or exit 6 before invoking reviewer",
    )
    p_cyc.add_argument(
        "--review",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Run independent reviewer after worker & verify gates (use --no-review for worker/verify-only cycles)",
    )
    _add_cycle_control_args(p_cyc)

    # status
    p_st = sub.add_parser("status", help="Inspect full job state and round artifacts")
    _add_common_store_args(p_st)
    p_st.add_argument("job_id")

    # jobs
    p_jobs = sub.add_parser("jobs", help="List recent jobs and active parallel slots")
    _add_common_store_args(p_jobs)
    p_jobs.add_argument("--limit", type=_positive_int, default=30)

    # accept
    p_acc = sub.add_parser("accept", help="Mark a job accepted and clean up its worktree (unless --keep-worktree)")
    _add_common_store_args(p_acc)
    p_acc.add_argument("job_id")
    p_acc.add_argument("--note", default="")
    p_acc.add_argument("--keep-worktree", action="store_true", help="Keep isolated worktree directory on accept")

    # cancel
    p_can = sub.add_parser("cancel", help="Request cancellation of a running job or cancel an inactive job")
    _add_common_store_args(p_can)
    p_can.add_argument("job_id")
    p_can.add_argument("--reason", default="")
    p_can.add_argument("--keep-worktree", action="store_true", help="Keep isolated worktree directory on cancel")

    # revert
    p_revert = sub.add_parser(
        "revert",
        help="Safely revert ONLY files touched by a job (or remove its worktree) without touching unrelated WIP",
    )
    _add_common_store_args(p_revert)
    p_revert.add_argument("job_id")
    p_revert.add_argument("--reason", default="")

    _add_prune_parser(sub)
    _add_doctor_parser(sub)
    _add_apply_parser(sub)

    return parser


def _ensure_utf8_stdio() -> None:
    # Piped Windows consoles default to cp936/cp1252; the JSON stdout contract is always UTF-8.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def _emit(data: dict[str, Any], *, pretty: bool = False) -> None:
    if pretty:
        payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    else:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        sys.stdout.write(payload)
    except UnicodeEncodeError:
        sys.stdout.buffer.write(payload.encode("utf-8"))
    sys.stdout.flush()


def _start_command(args: argparse.Namespace, store: JobStore, eff: dict[str, Any]) -> dict[str, Any]:
    merged = merge_cli_overrides(
        eff,
        {
            "backend": args.backend,
            "model": args.model,
            "effort": args.effort,
            "allow": args.allow,
            "deny": args.deny,
            "audit_logs": args.audit_log_unchanged,
            "verify_cmds": args.verify_cmd,
            "forbid_commit": (not args.allow_commit) if args.allow_commit is not None else None,
            "allow_opaque": args.allow_opaque,
            "allow_non_git": args.allow_non_git,
            "worktree": args.worktree,
            "quiet": args.quiet,
            "timeout": args.timeout,
            "max_output_tokens": args.max_output_tokens,
            "max_model_request_retries": args.max_model_request_retries,
        },
    )
    brief = _read_text_arg(args.brief, args.brief_file, "brief") or ""
    return start_job(
        store,
        cwd=args.cwd,
        brief=brief,
        backend=merged["backend"],
        role=args.role,
        model=merged["model"],
        effort=merged["effort"],
        job_id=args.job_id,
        allow_globs=merged["allow"],
        deny_globs=merged["deny"],
        audit_logs=merged["audit_logs"],
        verify_cmds=merged["verify_cmds"],
        forbid_commit=bool(merged["forbid_commit"]),
        allow_opaque=bool(merged["allow_opaque"]),
        allow_non_git=bool(merged["allow_non_git"]),
        enforce_verify=bool(merged["enforce_verify"]),
        review=bool(merged["review"]),
        use_worktree=bool(merged["worktree"]),
        quiet=bool(merged["quiet"]),
        timeout=int(merged["timeout"]),
        binary=args.binary,
        max_output_tokens=merged["max_output_tokens"],
        max_model_request_retries=merged["max_model_request_retries"],
        reviewer_backend=merged["reviewer_backend"],
        reviewer_model=merged["reviewer_model"],
        reviewer_effort=merged["reviewer_effort"],
        max_fix_rounds=int(merged["max_fix_rounds"]),
    )


def _cycle_command(args: argparse.Namespace, store: JobStore, eff: dict[str, Any]) -> dict[str, Any]:
    merged = merge_cli_overrides(
        eff,
        {
            "backend": args.backend,
            "model": args.model,
            "effort": args.effort,
            "reviewer_backend": args.reviewer_backend,
            "reviewer_model": args.reviewer_model,
            "reviewer_effort": args.reviewer_effort,
            "allow": args.allow,
            "deny": args.deny,
            "audit_logs": args.audit_log_unchanged,
            "verify_cmds": args.verify_cmd,
            "forbid_commit": (not args.allow_commit) if args.allow_commit is not None else None,
            "allow_opaque": args.allow_opaque,
            "allow_non_git": args.allow_non_git,
            "enforce_verify": args.enforce_verify,
            "review": args.review,
            "worktree": args.worktree,
            "quiet": args.quiet,
            "max_fix_rounds": args.max_fix_rounds,
            "timeout": args.timeout,
            "max_output_tokens": args.max_output_tokens,
            "max_model_request_retries": args.max_model_request_retries,
        },
    )
    brief = _read_text_arg(args.brief, args.brief_file, "brief")
    msg = _read_text_arg(args.message, args.message_file, "message")
    return run_cycle(
        store,
        cwd=args.cwd,
        brief=brief,
        resume_job_id=args.resume_job,
        reply_message=msg,
        backend=merged["backend"],
        model=merged["model"],
        effort=merged["effort"],
        reviewer_backend=(
            args.reviewer_backend if args.reviewer_backend is not None or args.resume_job else merged["reviewer_backend"]
        ),
        reviewer_model=(
            args.reviewer_model if args.reviewer_model is not None or args.resume_job else merged["reviewer_model"]
        ),
        reviewer_effort=(
            args.reviewer_effort if args.reviewer_effort is not None or args.resume_job else merged["reviewer_effort"]
        ),
        job_id=args.job_id,
        allow_globs=merged["allow"],
        deny_globs=merged["deny"],
        audit_logs=merged["audit_logs"],
        verify_cmds=merged["verify_cmds"],
        forbid_commit=bool(merged["forbid_commit"]),
        allow_opaque=bool(merged["allow_opaque"]),
        allow_non_git=bool(merged["allow_non_git"]),
        enforce_verify=(
            args.enforce_verify if args.enforce_verify is not None else (True if merged["enforce_verify"] else None)
        ),
        review=args.review if args.review is not None else (None if args.resume_job else bool(merged["review"])),
        use_worktree=bool(merged["worktree"]),
        quiet=bool(merged["quiet"]),
        max_fix_rounds=None if args.resume_job and args.max_fix_rounds is None else int(merged["max_fix_rounds"]),
        timeout=int(merged["timeout"]),
        worker_binary=args.worker_binary,
        reviewer_binary=args.reviewer_binary,
        max_output_tokens=merged["max_output_tokens"],
        max_model_request_retries=merged["max_model_request_retries"],
        max_credits=args.max_credits,
        max_cost_usd=args.max_cost_usd,
    )


def _dispatch_command(args: argparse.Namespace, store: JobStore, eff: dict[str, Any]) -> dict[str, Any]:
    if args.command == "doctor":
        return run_doctor(store, cwd=args.cwd, backends=args.backend, use_cache=not args.no_cache)
    if args.command == "start":
        return _start_command(args, store, eff)
    if args.command == "reply":
        msg = _read_text_arg(args.message, args.message_file, "message") or ""
        return reply_job(
            store,
            job_id=args.job_id,
            message=msg,
            quiet=bool(args.quiet if args.quiet is not None else eff["quiet"]),
            timeout=int(args.timeout if args.timeout is not None else eff["timeout"]),
            binary=args.binary,
        )
    if args.command == "review":
        return review_job(
            store,
            job_id=args.job_id,
            reviewer_backend=args.backend or eff["reviewer_backend"],
            reviewer_model=args.model or eff["reviewer_model"],
            reviewer_effort=args.effort or eff["reviewer_effort"],
            verify_cmds=args.verify_cmd,
            allow_opaque=bool(args.allow_opaque if args.allow_opaque is not None else eff["allow_opaque"]),
            quiet=bool(args.quiet if args.quiet is not None else eff["quiet"]),
            timeout=int(args.timeout if args.timeout is not None else eff["timeout"]),
            binary=args.binary,
        )
    if args.command == "cycle":
        return _cycle_command(args, store, eff)
    if args.command == "apply":
        if args.check_overlaps:
            return check_patch_overlaps(store, args.job_ids)
        if len(args.job_ids) != 1:
            raise RelayError("invalid_args", "apply requires exactly one JOB_ID unless --check-overlaps is used")
        return apply_job_patch(
            store,
            job_id=args.job_ids[0],
            target_cwd=args.target_cwd,
            check_only=args.check,
            three_way=args.three_way,
            accept_after=args.accept,
        )
    if args.command == "status":
        return show_status(store, job_id=args.job_id)
    if args.command == "jobs":
        return list_jobs_summary(store, limit=args.limit)
    if args.command == "accept":
        return accept_job(store, job_id=args.job_id, note=args.note, keep_worktree=args.keep_worktree)
    if args.command == "cancel":
        return cancel_job(store, job_id=args.job_id, reason=args.reason, keep_worktree=args.keep_worktree)
    if args.command == "revert":
        return revert_job(store, job_id=args.job_id, reason=args.reason)
    if args.command == "prune":
        return prune_jobs(
            store,
            keep_last=args.keep_last,
            older_than_days=args.older_than_days,
            dry_run=bool(args.dry_run),
        )
    raise RelayError("unknown_command", f"Unsupported command: {args.command}")


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    pretty = False

    try:
        args = parser.parse_args(argv)
        pretty = bool(getattr(args, "pretty", False))

        if args.command == "probe":
            if args.binary is not None and len(args.backend) != 1:
                raise RelayError("conflicting_args", "--binary requires exactly one --backend")
            binaries = {args.backend[0]: args.binary} if args.binary is not None else None
            if args.no_cache:
                out = probe_backends(names=args.backend or None, binaries=binaries)
            else:
                out = probe_backends_cached(
                    names=args.backend or None,
                    binaries=binaries,
                    cache_path=(args.state_dir or default_state_dir()) / "probe_cache.json",
                    use_cache=True,
                    probe_fn=probe_backends,
                )
            _emit(out, pretty=pretty)
            return 0

        if args.command == "config":
            if args.config_command == "show":
                out = resolve_config(cwd=args.cwd, profile=args.profile, config_path=args.config)
                _emit(out, pretty=pretty)
                return 0
            raise RelayError("unknown_command", f"Unsupported config subcommand: {args.config_command}")

        store, eff = _resolve_store(args)
        out = _dispatch_command(args, store, eff)
        _emit(out, pretty=pretty)
        if args.command == "doctor":
            return 1 if out.get("status") == "fail" else 0
        if args.command == "apply":
            return 0
        return STATE_EXIT_CODES.get(str(out.get("state") or ""), 0)

    except RelayError as exc:
        _emit({"error": exc.to_dict()}, pretty=pretty)
        return 1
    except Exception as exc:  # pragma: no cover - defensive top-level boundary
        _emit({"error": {"code": "unexpected_error", "message": str(exc)}}, pretty=pretty)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
