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
from typing import Any

from .apply import apply_job_patch, check_patch_overlaps
from .bench import format_benchmark_output, run_benchmark
from .cli_parsers import build_parser
from .completions import completion_install_hint, generate_completion
from .config import merge_cli_overrides, resolve_config
from .core import RelayError
from .doctor import run_doctor
from .flow_graph import render_flow_graph
from .flow_spec import load_flow_spec, run_flow_spec
from .flows_admin import list_flows, prune_flows, show_flow
from .hub_cli import run_hub_command
from .init_cmd import run_init
from .mcp_http import run_mcp_command
from .mcp_server import serve_stdio
from .probe_cache import probe_backends_cached
from .prune import prune_jobs
from .report import generate_job_report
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
from .runner_common import make_stderr_event_callback
from .schemas import export_schemas, get_schema
from .stats import collect_stats, format_stats_output
from .store import JobStore, default_state_dir
from .ui_server import run_ui_command
from .validate import render_validation_text, validate_file
from .tunnel import run_tunnel_command
from .watch import watch_loop

STATE_EXIT_CODES: dict[str, int] = {
    "need_input": 2,
    "blocked": 3,
    "review_failed": 4,
    "gate_failed": 5,
    "revert_incomplete": 5,
    "verify_failed": 6,
    "budget_exceeded": 6,
}


def _read_text_arg(inline: str | None, file_path: str | None, label: str) -> str | None:
    if inline and file_path:
        raise RelayError("conflicting_args", f"Specify either --{label} or --{label}-file, not both")
    if file_path:
        p = Path(file_path)
        if not p.is_file():
            raise RelayError("file_not_found", f"--{label}-file not found: {p}")
        return p.read_text(encoding="utf-8-sig")
    return inline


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


def _phase_event_options(args: argparse.Namespace) -> tuple[bool, dict[str, Any]]:
    streaming = bool(getattr(args, "stream_events", False))
    kwargs = {"on_event": make_stderr_event_callback(sys.stderr)} if streaming else {}
    return streaming, kwargs


def _start_command(args: argparse.Namespace, store: JobStore, eff: dict[str, Any]) -> dict[str, Any]:
    streaming, event_kwargs = _phase_event_options(args)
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
            "worktree_mode": args.worktree_mode,
            "protect_default_branch": args.protect_default_branch,
            "quiet": args.quiet,
            "timeout": args.timeout,
            "max_output_tokens": args.max_output_tokens,
            "max_model_request_retries": args.max_model_request_retries,
            "max_files_changed": args.max_files_changed,
            "max_diff_lines": args.max_diff_lines,
            "block_secrets": args.block_secrets,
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
        worktree_mode=merged["worktree_mode"],
        protect_default_branch=bool(merged["protect_default_branch"]),
        quiet=bool(merged["quiet"]) or streaming,
        timeout=int(merged["timeout"]),
        binary=args.binary,
        max_output_tokens=merged["max_output_tokens"],
        max_model_request_retries=merged["max_model_request_retries"],
        reviewer_backend=merged["reviewer_backend"],
        reviewer_model=merged["reviewer_model"],
        reviewer_effort=merged["reviewer_effort"],
        max_fix_rounds=int(merged["max_fix_rounds"]),
        max_files_changed=merged["max_files_changed"],
        max_diff_lines=merged["max_diff_lines"],
        block_secrets=bool(merged["block_secrets"]),
        **event_kwargs,
    )


def _cycle_command(args: argparse.Namespace, store: JobStore, eff: dict[str, Any]) -> dict[str, Any]:
    streaming, event_kwargs = _phase_event_options(args)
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
            "worktree_mode": args.worktree_mode,
            "protect_default_branch": args.protect_default_branch,
            "quiet": args.quiet,
            "max_fix_rounds": args.max_fix_rounds,
            "timeout": args.timeout,
            "max_output_tokens": args.max_output_tokens,
            "max_model_request_retries": args.max_model_request_retries,
            "max_files_changed": args.max_files_changed,
            "max_diff_lines": args.max_diff_lines,
            "block_secrets": args.block_secrets,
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
        worktree_mode=merged["worktree_mode"],
        protect_default_branch=bool(merged["protect_default_branch"]),
        quiet=bool(merged["quiet"]) or streaming,
        max_fix_rounds=None if args.resume_job and args.max_fix_rounds is None else int(merged["max_fix_rounds"]),
        timeout=int(merged["timeout"]),
        worker_binary=args.worker_binary,
        reviewer_binary=args.reviewer_binary,
        max_output_tokens=merged["max_output_tokens"],
        max_model_request_retries=merged["max_model_request_retries"],
        max_credits=args.max_credits,
        max_cost_usd=args.max_cost_usd,
        max_files_changed=merged["max_files_changed"],
        max_diff_lines=merged["max_diff_lines"],
        block_secrets=bool(merged["block_secrets"]),
        resume_reviewer=args.resume_reviewer,
        **event_kwargs,
    )


def _init_command(args: argparse.Namespace, store: JobStore) -> dict[str, Any]:
    return run_init(
        store,
        cwd=args.cwd,
        profile_out=args.profile_out,
        mcp_client=args.mcp,
        mcp_out=args.mcp_out,
        write=bool(args.write),
        force=bool(args.force),
        use_cache=not args.no_cache,
    )


def _watch_command(args: argparse.Namespace, store: JobStore) -> int:
    return watch_loop(
        store,
        notify=args.notify,
        once=bool(args.once),
        interval=args.interval,
        limit=args.limit,
        flow_limit=args.flow_limit,
        fmt=args.format,
        no_color=bool(args.no_color),
        max_ticks=args.max_ticks,
        job_id=args.job,
        event_limit=args.event_limit,
    )


def _config_command(args: argparse.Namespace, *, pretty: bool) -> int:
    if args.config_command == "show":
        out = resolve_config(cwd=args.cwd, profile=args.profile, config_path=args.config)
        _emit(out, pretty=pretty)
        return 0
    raise RelayError("unknown_command", f"Unsupported config subcommand: {args.config_command}")


def _schema_command(args: argparse.Namespace, *, pretty: bool) -> int:
    if args.output is not None:
        _emit(export_schemas(args.target, output_dir=args.output), pretty=pretty)
        return 0
    if args.target is not None:
        _emit(get_schema(args.target), pretty=pretty)
        return 0
    _emit(export_schemas(None, output_dir=None), pretty=pretty)
    return 0


def _validate_command(args: argparse.Namespace, *, pretty: bool) -> int:
    report = validate_file(args.file, target=args.target, strict=bool(args.strict))
    if args.raw:
        sys.stdout.write(render_validation_text(report))
        sys.stdout.flush()
    else:
        _emit(report, pretty=pretty)
    return 0 if report["valid"] else 1


def _stats_command(args: argparse.Namespace, store: JobStore, *, pretty: bool) -> int:
    if args.raw and args.output is not None:
        raise RelayError("conflicting_args", "--raw cannot be combined with --output")
    stats = collect_stats(store, days=args.days, backend=args.backend)
    if args.format == "json" and args.output is None and not args.raw:
        _emit(stats, pretty=pretty)
        return 0
    out = format_stats_output(stats, fmt=args.format, output_path=args.output)
    if args.raw:
        sys.stdout.write(str(out.get("content") or ""))
        sys.stdout.flush()
        return 0
    _emit(out, pretty=pretty)
    return 0


def _bench_command(args: argparse.Namespace, store: JobStore, *, pretty: bool) -> int:
    if args.raw and args.output is not None:
        raise RelayError("conflicting_args", "--raw cannot be combined with --output")
    if args.raw and args.format == "json":
        raise RelayError("conflicting_args", "--raw requires --format markdown or md")
    report = run_benchmark(
        store,
        cwd=args.cwd,
        backends=args.backend,
        runs=args.runs,
        include_probe=not args.no_probe,
        include_snapshot=not args.no_snapshot,
        include_cycle=not args.no_cycle,
    )
    out = format_benchmark_output(report, fmt=args.format, output_path=args.output)
    if args.raw:
        sys.stdout.write(str(out.get("content") or ""))
        sys.stdout.flush()
        return 0
    _emit(out, pretty=pretty)
    return 0


def _flows_graph_command(args: argparse.Namespace, *, pretty: bool) -> int:
    out = render_flow_graph(load_flow_spec(args.spec_file), fmt=args.format)
    if args.raw:
        sys.stdout.write(str(out.get("content") or ""))
        sys.stdout.flush()
        return 0
    _emit(out, pretty=pretty)
    return 0


def _flows_command(args: argparse.Namespace, store: JobStore, *, pretty: bool) -> int:
    if args.flows_command == "run":
        spec = load_flow_spec(args.spec_file)
        out = run_flow_spec(
            spec,
            cwd=args.cwd,
            store=store,
            flow_id=args.flow_id,
            resume_from=args.resume_from,
            dry_run=bool(args.dry_run),
            event_stream=sys.stderr if (args.stream_events or args.ansi_progress) else None,
            ansi_progress=bool(args.ansi_progress),
            max_workers=args.max_workers,
        )
        _emit(out, pretty=pretty)
        return 0 if args.dry_run or bool(out.get("ok")) else 1
    if args.flows_command == "list":
        out = list_flows(store, limit=args.limit)
    elif args.flows_command == "show":
        out = show_flow(store, args.flow_id)
    elif args.flows_command == "prune":
        out = prune_flows(
            store,
            keep_last=args.keep_last,
            older_than_days=args.older_than_days,
            dry_run=bool(args.dry_run),
        )
    else:
        raise RelayError("unknown_command", f"Unsupported flows subcommand: {args.flows_command}")
    _emit(out, pretty=pretty)
    return 0


def _report_command(args: argparse.Namespace, store: JobStore, *, pretty: bool) -> int:
    if args.raw and args.output is not None:
        raise RelayError("conflicting_args", "--raw cannot be combined with --output")
    out = generate_job_report(
        store,
        job_id=args.job_id,
        fmt=args.format,
        output_path=args.output,
        include_patch=not args.no_patch,
        max_patch_bytes=args.max_patch_bytes,
    )
    if args.raw:
        sys.stdout.write(str(out.get("content") or ""))
        sys.stdout.flush()
        return 0
    _emit(out, pretty=pretty)
    return 0


def _completions_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    script = generate_completion(args.shell, prog=args.prog, parser=parser)
    if args.json:
        normalized_shell = "powershell" if args.shell == "pwsh" else args.shell
        _emit(
            {
                "shell": normalized_shell,
                "prog": args.prog,
                "install_hint": completion_install_hint(args.shell),
                "script": script,
            },
            pretty=bool(args.pretty),
        )
    else:
        sys.stdout.write(script)
        sys.stdout.flush()
    return 0


def _dispatch_command(args: argparse.Namespace, store: JobStore, eff: dict[str, Any]) -> dict[str, Any]:
    if args.command == "doctor":
        fix_kwargs: dict[str, Any] = {}
        if args.fix or args.fix_dry_run:
            fix_kwargs = {"fix": bool(args.fix), "fix_dry_run": bool(args.fix_dry_run)}
        return run_doctor(store, cwd=args.cwd, backends=args.backend, use_cache=not args.no_cache, **fix_kwargs)
    if args.command == "start":
        return _start_command(args, store, eff)
    if args.command == "reply":
        msg = _read_text_arg(args.message, args.message_file, "message") or ""
        streaming, event_kwargs = _phase_event_options(args)
        return reply_job(
            store,
            job_id=args.job_id,
            message=msg,
            quiet=bool(args.quiet if args.quiet is not None else eff["quiet"]) or streaming,
            timeout=int(args.timeout if args.timeout is not None else eff["timeout"]),
            binary=args.binary,
            **event_kwargs,
        )
    if args.command == "review":
        streaming, event_kwargs = _phase_event_options(args)
        return review_job(
            store,
            job_id=args.job_id,
            reviewer_backend=args.backend or eff["reviewer_backend"],
            reviewer_model=args.model or eff["reviewer_model"],
            reviewer_effort=args.effort or eff["reviewer_effort"],
            verify_cmds=args.verify_cmd,
            allow_opaque=bool(args.allow_opaque if args.allow_opaque is not None else eff["allow_opaque"]),
            quiet=bool(args.quiet if args.quiet is not None else eff["quiet"]) or streaming,
            timeout=int(args.timeout if args.timeout is not None else eff["timeout"]),
            binary=args.binary,
            resume_reviewer=args.resume_reviewer,
            **event_kwargs,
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
        tokens = sys.argv[1:] if argv is None else argv
        try:
            args = parser.parse_args(tokens)
        except RelayError:
            if tokens[:1] == ["tunnel"]:
                raise RelayError("invalid_args", "Invalid tunnel options; see tunnel --help. Use key references only.") from None
            raise
        pretty = bool(getattr(args, "pretty", False))

        if args.command == "tunnel":
            return run_tunnel_command(args)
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

        if args.command == "completions":
            return _completions_command(args, parser)

        if args.command == "config":
            return _config_command(args, pretty=pretty)

        if args.command == "schema":
            return _schema_command(args, pretty=pretty)

        if args.command == "validate":
            return _validate_command(args, pretty=pretty)

        if args.command == "flows" and args.flows_command == "graph":
            return _flows_graph_command(args, pretty=pretty)

        store, eff = _resolve_store(args)
        if args.command == "init":
            out = _init_command(args, store)
            _emit(out, pretty=pretty)
            return 0
        if args.command == "watch":
            return _watch_command(args, store)
        if args.command == "stats":
            return _stats_command(args, store, pretty=pretty)
        if args.command == "bench":
            return _bench_command(args, store, pretty=pretty)
        if args.command == "flows":
            return _flows_command(args, store, pretty=pretty)
        if args.command == "mcp":
            return run_mcp_command(args, store, stdio_fn=serve_stdio)
        if args.command == "ui":
            return run_ui_command(args, store)
        if args.command in ("approve", "reject", "hub"):
            rc, payload = run_hub_command(args, store)
            print(payload) if isinstance(payload, str) else _emit(payload, pretty=pretty)
            return rc
        if args.command == "report":
            return _report_command(args, store, pretty=pretty)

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
