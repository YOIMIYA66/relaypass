"""Reproducible offline benchmark suite for relaypass hot paths; zero model credits, standard library only."""

from __future__ import annotations

import contextlib
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from . import __version__
from .adapters import get_adapter, list_backends
from .core import RelayError, utc_now
from .policy import capture_snapshot
from .probe_cache import probe_backends_cached
from .runner import probe_backends, run_cycle
from .store import JobStore

_FORMAT_ALIASES = {"json": "json", "markdown": "markdown", "md": "markdown"}
_SYNTHETIC_TRACKED_FILES = 10


def _stats(samples_ms: list[float]) -> dict[str, Any]:
    """Summarize millisecond samples with linear-interpolated p95."""
    ordered = sorted(samples_ms)
    count = len(ordered)
    if count == 0:
        raise RelayError("invalid_args", "stats requires at least one sample")
    rank = (count - 1) * 0.95
    lower = math.floor(rank)
    fraction = rank - lower
    p95 = ordered[lower] if fraction < 1e-9 else ordered[lower] + (ordered[lower + 1] - ordered[lower]) * fraction
    return {
        "runs": count,
        "min_ms": round(ordered[0], 2),
        "median_ms": round(statistics.median(ordered), 2),
        "p95_ms": round(p95, 2),
        "mean_ms": round(statistics.fmean(ordered), 2),
        "max_ms": round(ordered[-1], 2),
    }


def _elapsed_ms(start: float) -> float:
    return (time.perf_counter() - start) * 1000


def _run_git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _make_repo(repo: Path, *, tracked: int) -> Path:
    """Create a deterministic git repo with `tracked` committed files plus one untracked file."""
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init", "-q")
    _run_git(repo, "config", "user.email", "bench@example.com")
    _run_git(repo, "config", "user.name", "relaypass bench")
    for index in range(tracked):
        module = repo / "src" / f"module_{index:02d}.py"
        module.parent.mkdir(exist_ok=True)
        module.write_text(f"def value_{index}() -> int:\n    return {index}\n", encoding="utf-8", newline="\n")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "initial")
    (repo / "NOTES.md").write_text("untracked working-tree file\n", encoding="utf-8", newline="\n")
    return repo


def _bench_probe(names: list[str], runs: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="relaypass-bench-probe-") as tmp:
        cache_path = Path(tmp) / "probe-cache.json"
        start = time.perf_counter()
        probe_backends_cached(names, cache_path=cache_path, use_cache=True, probe_fn=probe_backends)
        cold_ms = _elapsed_ms(start)
        samples: list[float] = []
        result: dict[str, Any] = {}
        for _ in range(runs):
            start = time.perf_counter()
            result = probe_backends_cached(names, cache_path=cache_path, use_cache=True, probe_fn=probe_backends)
            samples.append(_elapsed_ms(start))
        warm = _stats(samples)
    available = sum(1 for item in result.get("backends", {}).values() if item.get("available") is True)
    median_ms = float(warm["median_ms"])
    return {
        **warm,
        "cold_ms": round(cold_ms, 2),
        "speedup": round(cold_ms / median_ms, 2) if median_ms > 0 else None,
        "backends_checked": len(names),
        "backends_available": available,
    }


def _snapshot_target(cwd: Path | None) -> tuple[Path | None, str]:
    if cwd is not None:
        target = Path(cwd).resolve()
        probe = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        if probe.returncode == 0 and probe.stdout.strip().lower() == "true":
            return target, "cwd"
    return None, "synthetic_tmp"


def _snapshot_stats(target: Path, runs: int) -> dict[str, Any]:
    samples: list[float] = []
    file_count = 0
    for _ in range(runs):
        start = time.perf_counter()
        snapshot = capture_snapshot(target)
        samples.append(_elapsed_ms(start))
        file_count = len(snapshot.files)
    return {**_stats(samples), "file_count": file_count}


def _bench_snapshot(cwd: Path | None, runs: int) -> dict[str, Any]:
    target, source = _snapshot_target(cwd)
    if target is not None:
        return {"repo_source": source, **_snapshot_stats(target, runs)}
    with tempfile.TemporaryDirectory(prefix="relaypass-bench-snapshot-") as tmp:
        repo = _make_repo(Path(tmp) / "repo", tracked=_SYNTHETIC_TRACKED_FILES)
        return {"repo_source": source, **_snapshot_stats(repo, runs)}


_FAKE_SCRIPT_ENV = "RELAYPASS_FAKE_SCRIPT"
_FAKE_STEPS: list[dict[str, Any]] = [
    {"expect_role": "worker", "response": "Benchmark round complete.\nRELAY_STATUS: DONE"},
    {"expect_role": "reviewer", "response": "No file changes to review.\nREVIEW_VERDICT: PASS"},
]


@contextlib.contextmanager
def _fake_script(steps: list[dict[str, Any]]) -> Iterator[None]:
    """Point the built-in fake adapter at a per-round script, restoring any caller setting afterwards."""
    with tempfile.TemporaryDirectory(prefix="relaypass-bench-script-") as tmp:
        script = Path(tmp) / "fake-script.json"
        script.write_text(json.dumps(steps), encoding="utf-8", newline="\n")
        previous = os.environ.get(_FAKE_SCRIPT_ENV)
        os.environ[_FAKE_SCRIPT_ENV] = str(script)
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop(_FAKE_SCRIPT_ENV, None)
            else:
                os.environ[_FAKE_SCRIPT_ENV] = previous


def _bench_cycle(store: JobStore, runs: int) -> dict[str, Any]:
    verify_cmd = f'"{sys.executable}" -B -c "pass"'
    with tempfile.TemporaryDirectory(prefix="relaypass-bench-cycle-") as tmp, _fake_script(_FAKE_STEPS * runs):
        root = Path(tmp)
        repo = _make_repo(root / "repo", tracked=3)
        cycle_store = JobStore(root / "state")
        samples: list[float] = []
        states: set[str] = set()
        verified = True
        for _ in range(runs):
            start = time.perf_counter()
            result = run_cycle(
                cycle_store,
                cwd=repo,
                brief="Benchmark cycle: report DONE without changing any files.",
                backend="fake",
                reviewer_backend="fake",
                allow_globs=["src/*.py"],
                verify_cmds=[verify_cmd],
                enforce_verify=True,
                max_fix_rounds=0,
                quiet=True,
            )
            samples.append(_elapsed_ms(start))
            states.add(str(result.get("state") or ""))
            last_verify = cycle_store.load_job(str(result["job_id"])).get("last_verify")
            verified = verified and isinstance(last_verify, dict) and last_verify.get("passed") is True
    return {**_stats(samples), "states": sorted(states), "verify_passed": verified}


def run_benchmark(
    store: JobStore,
    *,
    cwd: Path | None = None,
    backends: Sequence[str] | None = None,
    runs: int = 5,
    include_probe: bool = True,
    include_snapshot: bool = True,
    include_cycle: bool = True,
) -> dict[str, Any]:
    """Run the offline built-in suites; no live model backend is ever invoked and no credits are spent."""
    if isinstance(runs, bool) or not isinstance(runs, int) or runs < 1:
        raise RelayError("invalid_args", "runs must be an integer greater than or equal to 1")
    names = list(backends) if backends is not None else list_backends(include_fake=False)
    for name in names:
        get_adapter(name)
    return {
        "version": __version__,
        "timestamp": utc_now(),
        "platform": sys.platform,
        "python_version": platform.python_version(),
        "runs": runs,
        "benchmarks": {
            "probe": _bench_probe(names, runs) if include_probe else None,
            "snapshot_v2": _bench_snapshot(cwd, runs) if include_snapshot else None,
            "fake_gated_cycle": _bench_cycle(store, runs) if include_cycle else None,
        },
    }


def _table_row(name: str, bench: dict[str, Any] | None, notes: str) -> str:
    if bench is None:
        return f"| {name} | 0 | - | - | - | skipped |"
    cells = [name, bench["runs"], bench["min_ms"], bench["median_ms"], bench["p95_ms"], notes]
    return "| " + " | ".join(str(cell) for cell in cells) + " |"


def render_benchmark_markdown(report: dict[str, Any]) -> str:
    """Render a copy-paste-ready GitHub Flavored Markdown summary without any local absolute paths."""
    benchmarks = report.get("benchmarks") or {}
    probe = benchmarks.get("probe")
    snapshot = benchmarks.get("snapshot_v2")
    cycle = benchmarks.get("fake_gated_cycle")
    probe_notes = "skipped"
    if probe is not None:
        speedup = "n/a" if probe["speedup"] is None else f"{probe['speedup']}x"
        probe_notes = (
            f"cold {probe['cold_ms']} ms; speedup {speedup}; "
            f"{probe['backends_available']}/{probe['backends_checked']} backends available"
        )
    snapshot_notes = "skipped" if snapshot is None else f"repo={snapshot['repo_source']}; {snapshot['file_count']} dirty files"
    cycle_notes = "skipped" if cycle is None else f"backend=fake; credits=0; state={', '.join(cycle['states']) or 'n/a'}"
    lines = [
        "## relaypass benchmark",
        "",
        f"- Version: {report.get('version', '')}",
        f"- Timestamp: {report.get('timestamp', '')}",
        f"- Platform: {report.get('platform', '')}",
        f"- Python: {report.get('python_version', '')}",
        f"- Runs: {report.get('runs', '')}",
        "",
        "| Metric | Runs | Min ms | Median ms | P95 ms | Notes |",
        "| --- | --- | --- | --- | --- | --- |",
        _table_row("probe", probe, probe_notes),
        _table_row("snapshot_v2", snapshot, snapshot_notes),
        _table_row("fake_gated_cycle", cycle, cycle_notes),
        "",
    ]
    return "\n".join(lines)


def format_benchmark_output(
    report: dict[str, Any],
    *,
    fmt: str = "json",
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Render a benchmark report as JSON or Markdown text and optionally write it to disk."""
    normalized = _FORMAT_ALIASES.get(str(fmt or "").strip().lower())
    if normalized is None:
        raise RelayError("invalid_args", f"Unsupported benchmark format {fmt!r}; expected 'json', 'markdown', or 'md'")
    if normalized == "json":
        text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    else:
        text = render_benchmark_markdown(report)
    resolved: str | None = None
    if output_path is not None:
        target = Path(output_path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
        resolved = str(target)
    return {
        "format": normalized,
        "output_path": resolved,
        "bytes": len(text.encode("utf-8")),
        "content": text if output_path is None else None,
    }
