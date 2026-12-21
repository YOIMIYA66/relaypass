"""Argument parser construction for the relaypass command-line interface."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, NoReturn

from . import __version__
from .adapters import list_backends
from .core import DEFAULT_MAX_CONCURRENT, DEFAULT_TIMEOUT_SECONDS, RelayError
from .hub_cli import add_hub_subparsers
from .tunnel import add_tunnel_subparser
from .mcp_http import add_mcp_subparser
from .policy_worktree import VALID_WORKTREE_MODES
from .ui_server import add_ui_subparser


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


def _add_common_store_args(p: argparse.ArgumentParser, *, stream_events: bool = False) -> None:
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
    if stream_events:
        p.add_argument(
            "--stream-events", action="store_true", default=False,
            help="Emit structured NDJSON phase progress events to stderr",
        )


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
        "--worktree-mode",
        choices=VALID_WORKTREE_MODES,
        default=None,
        help="Worktree isolation strategy: never, auto (isolate on default branch or peer conflict), or always",
    )
    p.add_argument(
        "--protect-default-branch",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Fail fast instead of editing directly on the default branch (default: off)",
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
    p.add_argument(
        "--max-files-changed",
        type=_positive_int,
        default=None,
        help="Mechanical gate limit on maximum touched files per job (integer >= 1)",
    )
    p.add_argument(
        "--max-diff-lines",
        type=_positive_int,
        default=None,
        help="Mechanical gate limit on total added+removed diff lines per job (integer >= 1)",
    )
    p.add_argument(
        "--block-secrets",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Fail the mechanical gate if newly added lines contain high-confidence secret patterns",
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


def _add_completions_parser(sub: Any) -> None:
    p_completions = sub.add_parser("completions", help="Generate dynamic shell completion scripts")
    p_completions.add_argument(
        "shell",
        choices=("bash", "zsh", "powershell", "pwsh"),
        help="Target shell: bash, zsh, or powershell (alias: pwsh)",
    )
    p_completions.add_argument("--prog", default="relaypass", help="Executable name to complete (default: relaypass)")
    p_completions.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit JSON envelope with shell, prog, install_hint, and script",
    )
    p_completions.add_argument(
        "--pretty",
        action="store_true",
        default=False,
        help="Pretty-print indented JSON output when --json is set",
    )


def _add_doctor_parser(sub: Any) -> None:
    p_doctor = sub.add_parser("doctor", help="Diagnose runtime, Git, state, and backend readiness")
    _add_common_store_args(p_doctor)
    p_doctor.add_argument("--cwd", type=Path, default=None, help="Directory to inspect for Git readiness")
    p_doctor.add_argument("--backend", action="append", default=None, help="Specific backend(s) to probe (repeatable)")
    p_doctor.add_argument(
        "--no-cache", action="store_true", default=False, help="Bypass probe binary-fingerprint cache and probe live"
    )
    p_doctor.add_argument(
        "--fix",
        action="store_true",
        default=False,
        help="Safely auto-remediate missing state_dir, dead stale slots, and corrupt probe_cache.json",
    )
    p_doctor.add_argument(
        "--fix-dry-run",
        action="store_true",
        default=False,
        help="Preview safe doctor --fix remediations without writing to disk",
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


def _add_flows_parser(sub: Any) -> None:
    p_flows = sub.add_parser("flows", help="List, inspect, or prune persisted flow checkpoints")
    flows_sub = p_flows.add_subparsers(dest="flows_command", required=True, parser_class=_RelayArgumentParser)

    p_list = flows_sub.add_parser("list", help="List flow checkpoints newest first")
    _add_common_store_args(p_list)
    p_list.add_argument("--limit", type=_positive_int, default=30)

    p_show = flows_sub.add_parser("show", help="Show a full flow checkpoint and resume hint")
    _add_common_store_args(p_show)
    p_show.add_argument("flow_id", metavar="FLOW_ID")

    p_flows_run = flows_sub.add_parser("run", help="Run a declarative TOML DAG workflow")
    _add_common_store_args(p_flows_run)
    p_flows_run.add_argument(
        "spec_file", type=Path, metavar="FILE", help="Path to a declarative .toml flow specification"
    )
    p_flows_run.add_argument("--cwd", type=Path, default=Path("."))
    p_flows_run.add_argument("--flow-id", default=None)
    p_flows_run.add_argument("--resume-from", default=None)
    p_flows_run.add_argument("--dry-run", action="store_true", default=False)
    p_flows_run.add_argument(
        "--stream-events", action="store_true", default=False, help="Emit structured NDJSON flow events to stderr"
    )
    p_flows_run.add_argument(
        "--ansi-progress",
        action="store_true",
        default=False,
        help="Render single-line ANSI progress on stderr when TTY",
    )
    p_flows_run.add_argument("--max-workers", type=_positive_int, default=4)

    p_flows_graph = flows_sub.add_parser("graph", help="Render a declarative TOML flow DAG as ASCII, Mermaid, or JSON")
    p_flows_graph.add_argument(
        "spec_file", type=Path, metavar="FILE", help="Path to a declarative .toml flow specification"
    )
    p_flows_graph.add_argument(
        "--format", choices=("ascii", "mermaid", "json"), default="ascii", help="Output format: ascii, mermaid, or json"
    )
    p_flows_graph.add_argument(
        "--raw", action="store_true", default=False, help="Write raw graph text directly to stdout"
    )
    p_flows_graph.add_argument(
        "--pretty", action="store_true", help="Pretty-print indented JSON output (default: compact single-line JSON)"
    )

    p_prune = flows_sub.add_parser("prune", help="Delete flow checkpoints outside a retention policy")
    _add_common_store_args(p_prune)
    p_prune.add_argument("--keep-last", type=_non_negative_int, default=None, help="Keep the newest N flows")
    p_prune.add_argument("--older-than-days", type=float, default=None, help="Also prune flows older than this many days")
    p_prune.add_argument("--dry-run", action="store_true", help="Report deletions without removing checkpoints")


def _add_cycle_control_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--max-fix-rounds", type=_non_negative_int, default=None, help="Auto-fix iterations on verify/review FAIL (default: 1)")
    p.add_argument("--worker-binary", default=None)
    p.add_argument("--reviewer-binary", default=None)
    p.add_argument("--max-credits", type=float, default=None, help="Stop before another round at this credit total")
    p.add_argument("--max-cost-usd", type=float, default=None, help="Stop before another round at this USD cost")
    p.add_argument(
        "--resume-reviewer",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Warm-resume the prior reviewer session on Stage 2 re-review when the adapter supports it (default: auto)",
    )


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


def _add_mcp_parser(sub: Any) -> None:
    add_mcp_subparser(sub, _add_common_store_args)


def _add_report_parser(sub: Any) -> None:
    p_report = sub.add_parser("report", help="Render a standalone Markdown, HTML, or SARIF 2.1.0 job audit report")
    _add_common_store_args(p_report)
    p_report.add_argument("job_id", metavar="JOB_ID")
    p_report.add_argument(
        "--format",
        default="markdown",
        choices=("markdown", "md", "html", "sarif"),
        help="Output format: markdown (default), html, or sarif",
    )
    p_report.add_argument(
        "--output", type=Path, default=None, help="Write rendered report directly to this file path"
    )
    p_report.add_argument(
        "--no-patch", action="store_true", default=False, help="Omit changes.patch diff section from the report"
    )
    p_report.add_argument(
        "--max-patch-bytes", type=_positive_int, default=200_000, help="Maximum patch bytes embedded in report"
    )
    p_report.add_argument(
        "--raw",
        action="store_true",
        default=False,
        help="Write raw Markdown/HTML/SARIF content to stdout instead of JSON envelope",
    )


def _add_bench_parser(sub: Any) -> None:
    p_bench = sub.add_parser("bench", help="Run reproducible zero-credit benchmarks")
    _add_common_store_args(p_bench)
    p_bench.add_argument("--cwd", type=Path, default=None)
    p_bench.add_argument("--backend", action="append", default=None)
    p_bench.add_argument("--runs", type=_positive_int, default=5)
    p_bench.add_argument("--format", choices=("json", "markdown", "md"), default="json")
    p_bench.add_argument("--output", type=Path, default=None)
    p_bench.add_argument("--no-probe", action="store_true", default=False)
    p_bench.add_argument("--no-snapshot", action="store_true", default=False)
    p_bench.add_argument("--no-cycle", action="store_true", default=False)
    p_bench.add_argument(
        "--raw",
        action="store_true",
        default=False,
        help="Write raw Markdown table to stdout (requires --format markdown/md)",
    )


def _add_init_parser(sub: Any) -> None:
    p_init = sub.add_parser("init", help="Generate a starter project profile and optional MCP client config")
    _add_common_store_args(p_init)
    p_init.add_argument("--cwd", type=Path, default=Path("."))
    p_init.add_argument("--profile-out", type=Path, default=None)
    p_init.add_argument("--mcp", choices=("claude-desktop", "cursor", "generic"), default=None)
    p_init.add_argument("--mcp-out", type=Path, default=None)
    p_init.add_argument(
        "--write", action="store_true", default=False, help="Write generated files to disk (default: dry-run preview)"
    )
    p_init.add_argument(
        "--force", action="store_true", default=False, help="Overwrite existing files when combined with --write"
    )
    p_init.add_argument(
        "--no-cache", action="store_true", default=False, help="Bypass probe cache when detecting installed CLIs"
    )


def _add_watch_parser(sub: Any) -> None:
    p_watch = sub.add_parser("watch", help="Monitor active jobs and flow checkpoints")
    _add_common_store_args(p_watch)
    p_watch.add_argument("--notify", action="store_true", help="Send desktop alerts for new decisions and approvals")
    p_watch.add_argument("--once", action="store_true", default=False, help="Render one snapshot and exit")
    p_watch.add_argument("--interval", type=float, default=1.0, help="Refresh interval in seconds (default: 1.0)")
    p_watch.add_argument("--limit", type=_positive_int, default=15, help="Maximum recent jobs to show")
    p_watch.add_argument("--flow-limit", type=_positive_int, default=10, help="Maximum recent flow checkpoints to show")
    p_watch.add_argument(
        "--format", choices=("table", "json"), default="table", help="Output format: table (default) or json (NDJSON)"
    )
    p_watch.add_argument(
        "--no-color", action="store_true", default=False, help="Disable ANSI colors and screen clearing"
    )
    p_watch.add_argument("--max-ticks", type=_positive_int, default=None, help="Stop after N ticks (optional)")
    p_watch.add_argument("--job", default=None, help="Track a single job ID and its phase-event timeline")
    p_watch.add_argument(
        "--event-limit", type=_positive_int, default=20, help="Maximum recent phase events shown with --job (default: 20)"
    )


def _add_stats_parser(sub: Any) -> None:
    p_stats = sub.add_parser("stats", help="Summarize local job and flow telemetry (latency, gates, rework, spend)")
    _add_common_store_args(p_stats)
    p_stats.add_argument(
        "--days", type=float, default=None, help="Only include jobs and flows updated within the last N days"
    )
    p_stats.add_argument("--backend", default=None, help="Filter telemetry to a single backend name")
    p_stats.add_argument(
        "--format",
        choices=("json", "markdown", "md", "csv"),
        default="json",
        help="Output format: json (default), markdown/md, or csv",
    )
    p_stats.add_argument("--output", type=Path, default=None, help="Write rendered output directly to this file path")
    p_stats.add_argument(
        "--raw",
        action="store_true",
        default=False,
        help="Write raw formatted content directly to stdout (conflicts with --output)",
    )


def _add_schema_parser(sub: Any) -> None:
    p_schema = sub.add_parser("schema", help="Print or export JSON Schemas for config, flow, or job records")
    p_schema.add_argument(
        "target",
        nargs="?",
        choices=("config", "flow", "job"),
        default=None,
        help="Schema target: config, flow, or job (omit for all schemas)",
    )
    p_schema.add_argument(
        "--output", type=Path, default=None, help="Write generated *.schema.json file(s) into this directory"
    )
    p_schema.add_argument(
        "--pretty", action="store_true", help="Pretty-print indented JSON output (default: compact single-line JSON)"
    )


def _add_review_parser(sub: Any, backend_names: str) -> None:
    p_rev = sub.add_parser("review", help="Run a fresh read-only independent reviewer over a job's diff")
    _add_common_store_args(p_rev, stream_events=True)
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
    p_rev.add_argument(
        "--resume-reviewer",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Warm-resume the prior reviewer session when the adapter supports it (default: auto)",
    )


def _add_eval_parser(sub: Any) -> None:
    evaluation = sub.add_parser("eval", help="Local failure-case capture")
    export = evaluation.add_subparsers(dest="eval_command", required=True).add_parser(
        "export", help="Export sanitized failure cases to stdout or a file"
    )
    export.add_argument("--state-dir", type=Path)
    export.add_argument("--output", type=Path)
    export.add_argument("--format", choices=("jsonl", "json"), default="jsonl")
    export.add_argument("--kind", action="append", choices=("all", "gate", "verify", "review", "annotation"))
    export.add_argument("--since-days", type=_positive_int)
    export.add_argument("--limit", type=_positive_int, default=500)


def _add_validate_parser(sub: Any) -> None:
    p_val = sub.add_parser("validate", help="Validate a config, flow, or job file against schema and semantic rules")
    p_val.add_argument("file", type=Path, metavar="FILE", help="Path to .relaypass.toml, flow.toml, or job.json")
    p_val.add_argument(
        "--target",
        choices=("auto", "config", "flow", "job"),
        default="auto",
        help="Validation target: auto (default), config, flow, or job",
    )
    p_val.add_argument("--strict", action="store_true", default=False, help="Treat warnings as validation errors")
    p_val.add_argument("--raw", action="store_true", default=False, help="Write human-readable text instead of JSON")
    p_val.add_argument(
        "--pretty", action="store_true", help="Pretty-print indented JSON output (default: compact single-line JSON)"
    )


def build_parser() -> argparse.ArgumentParser:
    backend_names = "|".join(list_backends())
    parser = _RelayArgumentParser(
        prog="relaypass",
        description="Cross-platform multi-agent CLI collaboration, handoff, and mechanical safety gate relay.",
    )
    parser.add_argument("--version", action="version", version=f"relaypass {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_RelayArgumentParser)

    _add_probe_parser(sub, backend_names)
    _add_completions_parser(sub)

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
    _add_common_store_args(p_start, stream_events=True)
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
    _add_common_store_args(p_reply, stream_events=True)
    p_reply.add_argument("job_id", help="Job ID to continue")
    p_reply.add_argument("--message", default=None, help="Inline reply message")
    p_reply.add_argument("--message-file", default=None, help="Path to UTF-8 reply message file")
    p_reply.add_argument("--timeout", type=_positive_int, default=None)
    p_reply.add_argument("--binary", default=None, help="Explicit backend executable path")

    _add_review_parser(sub, backend_names)

    # cycle
    p_cyc = sub.add_parser(
        "cycle",
        help="Run automated Worker -> Mechanical Gate -> [Verify Gate] -> [Optional Reviewer] -> Auto-Fix loop",
    )
    _add_common_store_args(p_cyc, stream_events=True)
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
    _add_flows_parser(sub)
    _add_doctor_parser(sub)
    _add_init_parser(sub)
    _add_watch_parser(sub)
    _add_apply_parser(sub)
    _add_mcp_parser(sub)
    add_tunnel_subparser(sub)
    _add_report_parser(sub)
    _add_bench_parser(sub)
    _add_stats_parser(sub)
    _add_eval_parser(sub)
    _add_schema_parser(sub)
    _add_validate_parser(sub)
    add_hub_subparsers(sub, _add_common_store_args)
    add_ui_subparser(sub, _add_common_store_args)

    return parser
