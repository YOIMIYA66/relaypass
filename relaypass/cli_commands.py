"""CLI output and handlers for configuration, diagnostics, reports and flows."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .bench import format_benchmark_output, run_benchmark
from .completions import completion_install_hint, generate_completion
from .config import resolve_config
from .core import RelayError
from .flow_graph import render_flow_graph
from .flow_spec import load_flow_spec, run_flow_spec
from .flows_admin import list_flows, prune_flows, show_flow
from .init_cmd import run_init
from .report import generate_job_report
from .schemas import export_schemas, get_schema
from .stats import collect_stats, format_stats_output
from .store import JobStore
from .validate import render_validation_text, validate_file
from .watch import watch_loop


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
    config_cwd = Path(args.spec_file).expanduser().resolve().parent
    out = render_flow_graph(load_flow_spec(args.spec_file, config_cwd=config_cwd), fmt=args.format)
    if args.raw:
        sys.stdout.write(str(out.get("content") or ""))
        sys.stdout.flush()
        return 0
    _emit(out, pretty=pretty)
    return 0


def _flows_command(args: argparse.Namespace, store: JobStore, *, pretty: bool) -> int:
    if args.flows_command == "run":
        spec = load_flow_spec(args.spec_file, config_cwd=Path(args.cwd).expanduser().resolve())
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
