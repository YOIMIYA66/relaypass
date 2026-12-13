"""Regression coverage for the v1.2.0 benchmark and declarative-flow CLI wiring."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from relaypass.cli import main as cli_main
from relaypass.flow import FlowContext
from relaypass.flow_spec import load_flow_spec, parse_flow_spec, run_flow_spec, spec_to_mermaid

REPO = Path(__file__).resolve().parents[1]
FLOW_EXAMPLE = REPO / "examples" / "flow_pipeline.toml"


def _init_git_repo(repo: Path) -> None:
    repo.mkdir()
    (repo / "README.md").write_text("flow workspace\n", encoding="utf-8")
    commands = (
        ["init", "-q"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test User"],
        ["add", "README.md"],
        ["commit", "-q", "-m", "initial"],
    )
    for args in commands:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_bench_json_envelope_contains_snapshot_and_cycle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELAYPASS_FAKE_SCRIPT", raising=False)

    rc = cli_main([
        "bench", "--no-probe", "--runs", "1", "--state-dir", str(tmp_path / "state"),
    ])

    captured = capsys.readouterr()
    envelope = json.loads(captured.out)
    report = json.loads(envelope["content"])
    assert rc == 0
    assert envelope["format"] == "json"
    assert envelope["output_path"] is None
    assert report["benchmarks"]["snapshot_v2"]["runs"] == 1
    assert report["benchmarks"]["fake_gated_cycle"]["verify_passed"] is True


def test_bench_raw_markdown_writes_table_to_stdout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli_main([
        "bench", "--no-probe", "--no-cycle", "--runs", "1", "--format", "markdown", "--raw",
        "--state-dir", str(tmp_path / "state"),
    ])

    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out.startswith("## relaypass benchmark\n")
    assert "| Metric | Runs | Min ms | Median ms | P95 ms | Notes |" in captured.out
    assert "| snapshot_v2 | 1 |" in captured.out
    assert not captured.out.lstrip().startswith("{")


def test_bench_markdown_output_writes_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "reports" / "bench.md"

    rc = cli_main([
        "bench", "--no-probe", "--no-cycle", "--runs", "1", "--format", "markdown",
        "--output", str(output), "--state-dir", str(tmp_path / "state"),
    ])

    envelope = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert envelope["format"] == "markdown"
    assert envelope["output_path"] == str(output.resolve())
    assert envelope["content"] is None
    assert output.read_text(encoding="utf-8").startswith("## relaypass benchmark\n")


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--format", "json", "--raw"],
        ["--format", "markdown", "--raw", "--output", "bench.md"],
    ],
)
def test_bench_raw_rejects_conflicting_output_modes(
    extra_args: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli_main([
        "bench", "--no-probe", "--no-snapshot", "--no-cycle", "--state-dir", str(tmp_path / "state"),
        *extra_args,
    ])

    error = json.loads(capsys.readouterr().out)["error"]
    assert rc == 1
    assert error["code"] == "conflicting_args"


def test_flows_run_dry_run_returns_layers_and_mermaid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli_main([
        "flows", "run", str(FLOW_EXAMPLE), "--dry-run", "--state-dir", str(tmp_path / "state"),
    ])

    result = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert result["dry_run"] is True
    assert result["layers"] == [["architecture", "risks"], ["report"]]
    assert result["mermaid"].startswith("flowchart TD\n")


def test_flows_run_live_emits_ndjson_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELAYPASS_FAKE_SCRIPT", raising=False)
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    rc = cli_main([
        "flows", "run", str(FLOW_EXAMPLE), "--cwd", str(repo), "--state-dir", str(tmp_path / "state"),
        "--stream-events",
    ])

    captured = capsys.readouterr()
    result = json.loads(captured.out)
    events = [json.loads(line) for line in captured.err.splitlines() if line.strip()]
    assert rc == 0
    assert result["ok"] is True
    assert result["completed_steps"] == ["architecture", "risks", "report"]
    assert events[0]["event"] == "flow_started"
    assert events[-1]["event"] == "flow_completed"


def test_flows_run_missing_spec_returns_flow_spec_invalid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli_main([
        "flows", "run", str(tmp_path / "missing.toml"), "--state-dir", str(tmp_path / "state"),
    ])

    error = json.loads(capsys.readouterr().out)["error"]
    assert rc == 1
    assert error["code"] == "flow_spec_invalid"


def test_duplicate_dependencies_preserve_order_without_duplicate_mermaid_edges() -> None:
    spec = parse_flow_spec({
        "agents": {"reader": {"backend": "fake", "role": "readonly", "allow_non_git": True}},
        "steps": [
            {"id": "a", "kind": "run", "agent": "reader", "prompt": "A"},
            {"id": "b", "kind": "run", "agent": "reader", "prompt": "B", "depends_on": ["a", "a"]},
        ],
    })

    assert spec.steps[1].depends_on == ("a",)
    assert spec_to_mermaid(spec).count("n0 --> n1") == 1


def test_synthesize_receives_flow_max_workers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYPASS_FAKE_SCRIPT", raising=False)
    original = FlowContext.synthesize
    worker_limits: list[int] = []

    def recording_synthesize(
        self: FlowContext, *args: Any, max_workers: int = 4, **kwargs: Any
    ) -> Any:
        worker_limits.append(max_workers)
        return original(self, *args, max_workers=max_workers, **kwargs)

    monkeypatch.setattr(FlowContext, "synthesize", recording_synthesize)
    result = run_flow_spec(
        load_flow_spec(FLOW_EXAMPLE), cwd=tmp_path, state_dir=tmp_path / "state", max_workers=2
    )

    assert result["ok"] is True
    assert worker_limits == [2]
