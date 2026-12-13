from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from relaypass import bench
from relaypass.adapters import list_backends
from relaypass.core import RelayError, utc_now
from relaypass.store import JobStore

_ABSOLUTE_PATH_RE = re.compile(r"[A-Za-z]:[\\/]|/home/|/Users/")


def _init_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init", "-q"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test User"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8", newline="\n")
    (repo / "README.md").write_text("bench\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial"], check=True, capture_output=True)
    (repo / "TODO.md").write_text("dirty\n", encoding="utf-8", newline="\n")
    return repo


@pytest.fixture
def fake_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    # Cache hits are re-validated against a binary discoverable on PATH, so the stub points there.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    binary = bin_dir / ("relaypass-bench-probe" + (".exe" if os.name == "nt" else ""))
    binary.write_bytes(b"stub\n")
    if os.name != "nt":
        binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    calls: list[list[str]] = []

    def probe(names: list[str] | None, *, binaries: dict[str, str] | None = None) -> dict[str, Any]:
        calls.append(list(names or []))
        backends = {
            name: {"backend": name, "available": name != names[0], "binary": str(binary)}
            for name in names or []
        }
        return {"probed_at": utc_now(), "backends": backends}

    monkeypatch.setattr(bench, "probe_backends", probe)
    return SimpleNamespace(probe=probe, calls=calls, binary=binary)


def _assert_no_local_paths(text: str, *roots: Path) -> None:
    for root in roots:
        assert str(root.resolve()) not in text
        assert str(root) not in text
    assert _ABSOLUTE_PATH_RE.search(text) is None


def test_stats_single_sample_and_rounding():
    assert bench._stats([7.456]) == {
        "runs": 1, "min_ms": 7.46, "median_ms": 7.46, "p95_ms": 7.46, "mean_ms": 7.46, "max_ms": 7.46,
    }


def test_stats_even_count_interpolates_p95_and_uses_median_of_middle_pair():
    stats = bench._stats([40.0, 10.0, 30.0, 20.0])
    assert stats == {
        "runs": 4, "min_ms": 10.0, "median_ms": 25.0, "p95_ms": 38.5, "mean_ms": 25.0, "max_ms": 40.0,
    }


def test_stats_odd_count_lands_p95_on_exact_sample():
    stats = bench._stats([float(value) for value in range(21, 0, -1)])
    assert stats["median_ms"] == 11.0
    assert stats["p95_ms"] == 20.0
    assert stats["min_ms"] == 1.0 and stats["max_ms"] == 21.0
    assert stats["runs"] == 21


def test_stats_rejects_empty_samples():
    with pytest.raises(RelayError) as excinfo:
        bench._stats([])
    assert excinfo.value.code == "invalid_args"


def test_run_benchmark_full_suite(tmp_path: Path, fake_probe: SimpleNamespace):
    repo = _init_repo(tmp_path / "repo")
    store = JobStore(tmp_path / "state")

    report = bench.run_benchmark(store, cwd=repo, runs=2)

    assert report["version"]
    assert report["timestamp"]
    assert report["platform"] == sys.platform
    assert report["runs"] == 2
    expected_backends = len(list_backends(include_fake=False))
    probe = report["benchmarks"]["probe"]
    assert probe["runs"] == 2
    assert probe["backends_checked"] == expected_backends
    assert probe["backends_available"] == expected_backends - 1
    assert probe["speedup"] is not None and probe["speedup"] > 0
    assert probe["min_ms"] <= probe["median_ms"] <= probe["p95_ms"] <= probe["max_ms"]
    # Cached hits never spawn a CLI probe again; only the unavailable backend is re-probed on warm calls.
    names = list_backends(include_fake=False)
    assert fake_probe.calls == [names, [names[0]], [names[0]]]

    snapshot = report["benchmarks"]["snapshot_v2"]
    assert snapshot["repo_source"] == "cwd"
    assert snapshot["runs"] == 2 and snapshot["file_count"] == 1

    cycle = report["benchmarks"]["fake_gated_cycle"]
    assert cycle["runs"] == 2 and cycle["states"] == ["ready_for_final_review"]
    assert cycle["verify_passed"] is True
    _assert_no_local_paths(json.dumps(report), tmp_path)


def test_run_benchmark_uses_synthetic_repo_outside_git(tmp_path: Path, fake_probe: SimpleNamespace):
    non_git = tmp_path / "plain"
    non_git.mkdir()
    store = JobStore(tmp_path / "state")

    report = bench.run_benchmark(
        store, cwd=non_git, runs=2, include_probe=False, include_cycle=False
    )

    snapshot = report["benchmarks"]["snapshot_v2"]
    assert snapshot["repo_source"] == "synthetic_tmp"
    assert snapshot["runs"] == 2 and snapshot["file_count"] == 1
    assert not list(non_git.iterdir())
    assert report["benchmarks"]["probe"] is None and report["benchmarks"]["fake_gated_cycle"] is None


def test_run_benchmark_skipped_suites_are_none(tmp_path: Path):
    report = bench.run_benchmark(
        JobStore(tmp_path / "state"), runs=1, include_probe=False, include_snapshot=False, include_cycle=False
    )
    assert report["benchmarks"] == {"probe": None, "snapshot_v2": None, "fake_gated_cycle": None}


def test_fake_gated_cycle_passes_review_and_restores_fake_script_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", "caller-script.json")
    first = bench._bench_cycle(JobStore(tmp_path / "state-a"), 1)
    assert first["states"] == ["ready_for_final_review"]
    assert first["verify_passed"] is True
    assert os.environ["RELAYPASS_FAKE_SCRIPT"] == "caller-script.json"

    monkeypatch.delenv("RELAYPASS_FAKE_SCRIPT")
    bench._bench_cycle(JobStore(tmp_path / "state-b"), 1)
    assert "RELAYPASS_FAKE_SCRIPT" not in os.environ


@pytest.mark.parametrize("runs", [0, -3, True, 1.5, "3"])
def test_run_benchmark_rejects_invalid_runs(tmp_path: Path, runs: Any):
    with pytest.raises(RelayError) as excinfo:
        bench.run_benchmark(JobStore(tmp_path / "state"), runs=runs, include_probe=False, include_snapshot=False)
    assert excinfo.value.code == "invalid_args"


def test_render_benchmark_markdown_is_copy_paste_ready(tmp_path: Path, fake_probe: SimpleNamespace):
    repo = _init_repo(tmp_path / "repo")
    report = bench.run_benchmark(JobStore(tmp_path / "state"), cwd=repo, runs=2)

    markdown = bench.render_benchmark_markdown(report)

    lines = markdown.splitlines()
    assert lines[0] == "## relaypass benchmark"
    assert f"- Platform: {sys.platform}" in lines and "- Runs: 2" in lines
    header = lines.index("| Metric | Runs | Min ms | Median ms | P95 ms | Notes |")
    assert lines[header + 1] == "| --- | --- | --- | --- | --- | --- |"
    rows = lines[header + 2 : header + 5]
    assert [row.split("|")[1].strip() for row in rows] == ["probe", "snapshot_v2", "fake_gated_cycle"]
    probe = report["benchmarks"]["probe"]
    assert all(len(row.split("|")) == 8 for row in rows)
    assert f"cold {probe['cold_ms']} ms; speedup {probe['speedup']}x" in rows[0]
    assert "repo=cwd; 1 dirty files" in rows[1]
    assert "backend=fake; credits=0; state=ready_for_final_review" in rows[2]
    assert markdown.endswith("\n")
    _assert_no_local_paths(markdown, tmp_path)


def test_render_benchmark_markdown_marks_skipped_suites():
    report = {
        "version": "0.0.0", "timestamp": "t", "platform": "test", "python_version": "3.11.0", "runs": 1,
        "benchmarks": {"probe": None, "snapshot_v2": None, "fake_gated_cycle": None},
    }
    markdown = bench.render_benchmark_markdown(report)
    assert markdown.count("| skipped |") == 3
    assert "| probe | 0 | - | - | - | skipped |" in markdown


def test_format_benchmark_output_writes_json_and_markdown(tmp_path: Path, fake_probe: SimpleNamespace):
    repo = _init_repo(tmp_path / "repo")
    report = bench.run_benchmark(
        JobStore(tmp_path / "state"), cwd=repo, runs=1, include_probe=False, include_cycle=False
    )

    json_path = tmp_path / "out" / "bench.json"
    json_out = bench.format_benchmark_output(report, fmt="json", output_path=json_path)
    assert json_out["format"] == "json" and json_out["output_path"] == str(json_path.resolve())
    assert json_out["content"] is None and json_out["bytes"] == json_path.stat().st_size
    raw = json_path.read_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n")
    assert json.loads(raw.decode("utf-8")) == report

    md_path = tmp_path / "bench.md"
    md_out = bench.format_benchmark_output(report, fmt="md", output_path=md_path)
    assert md_out["format"] == "markdown" and md_out["output_path"] == str(md_path.resolve())
    assert md_path.read_text(encoding="utf-8") == bench.render_benchmark_markdown(report)

    inline = bench.format_benchmark_output(report, fmt="markdown")
    assert inline["output_path"] is None
    assert inline["content"] == bench.render_benchmark_markdown(report)


@pytest.mark.parametrize("fmt", ["csv", "", "jsonnet"])
def test_format_benchmark_output_rejects_invalid_format(fmt: str):
    with pytest.raises(RelayError) as excinfo:
        bench.format_benchmark_output({}, fmt=fmt)
    assert excinfo.value.code == "invalid_args"
