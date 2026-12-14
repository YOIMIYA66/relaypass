"""End-to-end CLI, schema, flow, and cross-track integration tests for relaypass v1.7.0."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from relaypass import __version__, cli, flow as flow_mod, runner as runner_mod, runner_rereview as rr
from relaypass.adapters.fake import FakeAdapter
from relaypass.completions import extract_cli_spec
from relaypass.core import build_prior_review_block, build_rereview_prompt, extract_blocking_findings
from relaypass.schemas import get_schema, validate_against_schema
from relaypass.store import JobStore


def _init_repo(repo: Path) -> None:
    (repo / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
    (repo / "src" / "app.py").write_text("value = 0\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial"], check=True)


def test_version_and_core_rereview_unification() -> None:
    assert tuple(int(part) for part in __version__.split(".")[:3]) >= (1, 7, 0)
    assert rr.extract_blocking_findings is extract_blocking_findings
    assert rr.build_prior_review_block is build_prior_review_block
    assert rr.build_warm_rereview_prompt is build_rereview_prompt


def test_cli_cycle_and_review_resume_reviewer_flags_and_completions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = extract_cli_spec()
    for cmd_name in ("review", "cycle"):
        flags = {flag for opt in spec["subcommands"][cmd_name]["options"] for flag in opt["flags"]}
        assert "--resume-reviewer" in flags and "--no-resume-reviewer" in flags

    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    monkeypatch.setattr(FakeAdapter, "supports_reviewer_resume", True, raising=False)
    steps = [
        {"session_id": "w-1", "writes": {"src/app.py": "value = 1\n"}, "response": "Done.\nRELAY_STATUS: DONE"},
        {
            "session_id": "r-1",
            "expect_role": "reviewer",
            "response": "- P1: wrong value in src/app.py:1\nREVIEW_VERDICT: FAIL\nREVIEW_SUMMARY: fix value",
        },
        {"expect_resume": True, "writes": {"src/app.py": "value = 2\n"}, "response": "Fixed.\nRELAY_STATUS: DONE"},
        {
            "expect_role": "reviewer",
            "expect_resume": False,
            "expect_prompt_contains": ["## Prior Blocking Findings", "## Required Review Format"],
            "response": "Looks good.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: resolved",
        },
    ]
    script = tmp_path / "steps.json"
    script.write_text(json.dumps(steps), encoding="utf-8")
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))

    rc = cli.main(
        [
            "cycle",
            "--cwd",
            str(repo),
            "--state-dir",
            str(state),
            "--backend",
            "fake",
            "--allow",
            "src/**",
            "--no-resume-reviewer",
            "--brief",
            "Update value",
            "--quiet",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "ready_for_final_review"
    assert payload["last_review"]["resumed"] is False
    # Verify cold re-review prompt placed Prior Blocking Findings BEFORE Required Review Format.
    job = JobStore(state).load_job(payload["job_id"])
    r4_prompt = Path(job["rounds"][3]["prompt_path"]).read_text(encoding="utf-8")
    assert r4_prompt.index("## Prior Blocking Findings") < r4_prompt.index("## Required Review Format")
    assert validate_against_schema(job, get_schema("job")) == []


def test_cli_config_show_honors_env_max_concurrent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELAYPASS_MAX_CONCURRENT", "7")
    rc = cli.main(["config", "show", "--cwd", str(tmp_path)])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["resolved"]["max_concurrent"] == 7


def test_flow_to_result_handles_review_clarify_and_contradictory_pass(tmp_path: Path) -> None:
    full_report = tmp_path / "review.md"
    full_report.write_text("- P1: blocking defect in src/app.py:4\n", encoding="utf-8")
    clarify_report = tmp_path / "clarify.md"
    clarify_report.write_text("REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: all good\n", encoding="utf-8")
    payload: dict[str, Any] = {
        "job_id": "j-clarify",
        "state": "review_failed",
        "touched_files": ["src/app.py"],
        "last_round": {
            "kind": "review_clarify",
            "response_path": str(clarify_report),
            "parsed": {"status": "PASS", "summary": "all good"},
            "gate": {"passed": True},
        },
        "last_review": {
            "verdict": "FAIL",
            "summary": "Clarify turn returned PASS but the original review listed blocking findings; fail-closed.",
            "gate_passed": True,
            "report_path": str(full_report),
            "resumed": False,
            "clarified": True,
        },
    }
    ctx = flow_mod.FlowContext(cwd=tmp_path, store=JobStore(tmp_path / "state"))
    step = flow_mod._to_result(ctx, "review", payload)
    assert step.status == "FAIL"
    assert "fail-closed" in step.summary
    assert "blocking defect in src/app.py:4" in step.response_text
    assert step.gate_passed is True


def test_verify_fix_after_review_fix_preserves_incremental_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setattr(FakeAdapter, "supports_reviewer_resume", True, raising=False)
    seen_prompts: list[str] = []
    original = FakeAdapter.run_round

    def record(self: FakeAdapter, **kwargs: Any) -> Any:
        seen_prompts.append(kwargs["prompt"])
        return original(self, **kwargs)

    monkeypatch.setattr(FakeAdapter, "run_round", record)
    # Round 1 worker writes broken value=1 (passes verify), Round 2 reviewer fails,
    # Round 3 review-fix writes value=2 (fails verify), Round 4 verify-fix writes value=3 (passes verify),
    # Round 5 warm re-review must see +value = 3 vs pre-fix value = 1.
    verify_cmd = "python -c \"import pathlib, sys; txt = pathlib.Path('src/app.py').read_text(); sys.exit(0 if 'value = 2' not in txt else 1)\""
    steps = [
        {"session_id": "w-1", "writes": {"src/app.py": "value = 1\n"}, "response": "Done.\nRELAY_STATUS: DONE"},
        {
            "session_id": "r-1",
            "expect_role": "reviewer",
            "response": "- P1: value must be 3\nREVIEW_VERDICT: FAIL\nREVIEW_SUMMARY: wrong value",
        },
        {"expect_resume": True, "writes": {"src/app.py": "value = 2\n"}, "response": "Tried 2.\nRELAY_STATUS: DONE"},
        {"expect_resume": True, "writes": {"src/app.py": "value = 3\n"}, "response": "Fixed to 3.\nRELAY_STATUS: DONE"},
        {
            "expect_role": "reviewer",
            "expect_resume": True,
            "expect_prompt_contains": ["-value = 1", "+value = 3"],
            "response": "Resolved.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
        },
    ]
    script = tmp_path / "verify_fix_steps.json"
    script.write_text(json.dumps(steps), encoding="utf-8")
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))

    result = runner_mod.run_cycle(
        JobStore(tmp_path / "state"),
        cwd=repo,
        brief="Set value to 3",
        backend="fake",
        allow_globs=["src/**"],
        verify_cmds=[verify_cmd],
        enforce_verify=True,
        max_fix_rounds=2,
        review=True,
        quiet=True,
    )
    assert result["state"] == "ready_for_final_review"
    assert result["last_review"]["resumed"] is True
    assert "-value = 1" in seen_prompts[-1] and "+value = 3" in seen_prompts[-1]
