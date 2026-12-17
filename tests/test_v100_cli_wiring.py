from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from relaypass import cli
from relaypass.mcp_server import RelaypassMcpServer
from relaypass.store import JobStore

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_TOOLS = {
    "relaypass_probe",
    "relaypass_doctor",
    "relaypass_start",
    "relaypass_reply",
    "relaypass_review",
    "relaypass_cycle",
    "relaypass_status",
    "relaypass_jobs",
    "relaypass_apply",
    "relaypass_accept",
    "relaypass_revert",
    "relaypass_cancel",
    "relaypass_prune",
    "relaypass_report",
    "relaypass_flow_run",
    "relaypass_dispatch",
    "relaypass_poll",
    "relaypass_wait",
    "relaypass_repo_status",
    "relaypass_repo_diff",
    "relaypass_repo_read",
    "relaypass_stats",
    "relaypass_validate",
    "relaypass_thread_create",
    "relaypass_artifact_put",
    "relaypass_artifact_get",
    "relaypass_artifact_list",
    "relaypass_thread_update",
    "relaypass_thread_list",
    "relaypass_thread_get",
    "relaypass_post_message",
    "relaypass_inbox",
    "relaypass_request_decision",
    "relaypass_submit_decision",
    "relaypass_decisions",
    "relaypass_submit_review",
    "relaypass_request_revision",
    "relaypass_approve",
    "relaypass_approvals",
    "relaypass_reserve_files",
}
PATCH_MARKER = "V100_PATCH_MARKER"


def _seed_report_job(state: Path, *, job_id: str = "job-report", state_name: str = "completed") -> str:
    store = JobStore(state)
    job_dir = store.job_dir(job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    patch = job_dir / "changes.patch"
    patch.write_text(f"diff --git a/module.py b/module.py\n+{PATCH_MARKER}\n", encoding="utf-8")
    store.create_job(
        {
            "job_id": job_id,
            "state": state_name,
            "created_at": "2026-12-11T00:00:00+00:00",
            "updated_at": "2026-12-11T00:00:00+00:00",
            "cwd": str(state.parent),
            "role": "worker",
            "backend": "fake",
            "model": "test-model",
            "effort": None,
            "brief": "Exercise the report CLI.",
            "allow_globs": ["module.py"],
            "deny_globs": [],
            "touched_files": ["module.py"],
            "patch_path": str(patch),
            "rounds": [],
            "last_verify": None,
            "last_review": None,
            "last_error": None,
        }
    )
    return job_id


def _report_args(state: Path, job_id: str, *extra: str) -> list[str]:
    return ["report", "--state-dir", str(state), job_id, *extra]


def _run_json(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    rc = cli.main(argv)
    return rc, json.loads(capsys.readouterr().out)


def test_report_json_returns_markdown_content(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    job_id = _seed_report_job(state)

    rc, result = _run_json(_report_args(state, job_id), capsys)

    assert rc == 0
    assert result["format"] == "markdown"
    assert result["content"].startswith(f"# relaypass audit report — {job_id}")
    assert PATCH_MARKER in result["content"]
    assert result["output_path"] is None


def test_report_html_output_writes_offline_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    job_id = _seed_report_job(state)
    output = tmp_path / "reports" / "report.html"

    rc, result = _run_json(
        _report_args(state, job_id, "--format", "html", "--output", str(output)), capsys
    )

    assert rc == 0
    assert result["format"] == "html"
    assert result["output_path"] == str(output.resolve())
    assert result["content"] is None
    rendered = output.read_text(encoding="utf-8")
    assert rendered.startswith("<!doctype html>")
    assert "<style>" in rendered
    assert "<script" not in rendered.lower()
    assert "<link" not in rendered.lower()


def test_report_raw_html_writes_content_without_json_envelope(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    job_id = _seed_report_job(state)

    rc = cli.main(_report_args(state, job_id, "--format", "html", "--raw"))
    raw = capsys.readouterr().out

    assert rc == 0
    assert raw.startswith("<!doctype html>")
    with pytest.raises(json.JSONDecodeError):
        json.loads(raw)


def test_report_raw_and_output_conflict(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    job_id = _seed_report_job(state)

    rc, result = _run_json(
        _report_args(state, job_id, "--raw", "--output", str(tmp_path / "report.md")), capsys
    )

    assert rc == 1
    assert result["error"]["code"] == "conflicting_args"


def test_report_gate_failed_job_is_a_successful_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    job_id = _seed_report_job(state, state_name="gate_failed")

    rc, result = _run_json(_report_args(state, job_id), capsys)

    assert rc == 0
    assert result["state"] == "gate_failed"


def test_report_no_patch_omits_patch_content(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    job_id = _seed_report_job(state)

    rc, result = _run_json(_report_args(state, job_id, "--no-patch"), capsys)

    assert rc == 0
    assert result["summary"]["patch_included"] is False
    assert "## Changes Patch" not in result["content"]
    assert PATCH_MARKER not in result["content"]


def test_mcp_main_uses_resolved_store_without_json_cli_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    calls: list[RelaypassMcpServer] = []

    def fake_serve(server: RelaypassMcpServer) -> int:
        calls.append(server)
        return 0

    monkeypatch.setattr(cli, "serve_stdio", fake_serve)

    rc = cli.main(["mcp", "--state-dir", str(state), "--max-concurrent", "2"])

    assert rc == 0
    assert capsys.readouterr().out == ""
    assert len(calls) == 1
    assert calls[0].store.root == state
    assert calls[0].store.max_concurrent == 2


def test_mcp_subprocess_initialize_and_tools_list_have_clean_jsonrpc_stdout(tmp_path: Path) -> None:
    state = tmp_path / "state"
    empty_config = tmp_path / "empty.toml"
    empty_config.write_text("", encoding="utf-8")
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "wiring-test", "version": "1.0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    request = "".join(json.dumps(message, separators=(",", ":")) + "\n" for message in messages)
    env = dict(os.environ, RELAYPASS_CONFIG=str(empty_config))

    result = subprocess.run(
        [sys.executable, "-m", "relaypass", "mcp", "--state-dir", str(state)],
        cwd=ROOT,
        input=request,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 2, result.stdout
    responses = [json.loads(line) for line in lines]
    assert [response["jsonrpc"] for response in responses] == ["2.0", "2.0"]
    assert [response["id"] for response in responses] == [1, 2]
    assert responses[0]["result"]["serverInfo"]["name"] == "relaypass"
    tools = responses[1]["result"]["tools"]
    assert len(tools) == 40
    assert {tool["name"] for tool in tools} == EXPECTED_TOOLS
