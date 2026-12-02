"""End-to-end orchestration and CLI tests using the deterministic FakeAdapter."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from agent_relay.cli import main as cli_main


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "runs").mkdir(exist_ok=True)
    (repo / "runs" / "test_access.log").write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict]:
    rc = cli_main(argv)
    out = capsys.readouterr().out
    return rc, json.loads(out)


def test_cycle_bidirectional_need_input_autofix_and_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo)

    script = tmp_path / "script.json"
    script.write_text(
        json.dumps([
            # Round 1: Worker pauses to ask coordinator a clarifying question
            {
                "expect_role": "worker",
                "expect_resume": False,
                "session_id": "sess-worker-001",
                "response": "Need clarification.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: Keep int return type?\nRELAY_SUMMARY: asked",
                "credits": 0.25,
            },
            # Round 2: Worker resumes SAME session, makes initial edit (with small flaw)
            {
                "expect_role": "worker",
                "expect_resume": True,
                "expect_prompt_contains": ["Yes, keep int."],
                "writes": {"src/calc.py": "def add(a, b):\n    return int(a + b)\n"},
                "response": "Edited calc.py.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: fixed add()",
                "credits": 0.30,
            },
            # Round 3: Fresh zero-context Reviewer returns FAIL
            {
                "expect_role": "reviewer",
                "expect_resume": False,
                "expect_prompt_contains": ["src/calc.py"],
                "response": "P1: src/calc.py:2 casts floats to int silently.\nREVIEW_VERDICT: FAIL\nREVIEW_SUMMARY: drop int() cast",
                "credits": 0.40,
            },
            # Round 4: Auto-fix resumes SAME worker session with reviewer findings
            {
                "expect_role": "worker",
                "expect_resume": True,
                "expect_prompt_contains": ["casts floats to int silently"],
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
                "response": "Dropped cast.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: removed int() cast",
                "credits": 0.20,
            },
            # Round 5: Fresh Reviewer returns PASS
            {
                "expect_role": "reviewer",
                "expect_resume": False,
                "response": "Verified.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean fix",
                "credits": 0.35,
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_RELAY_FAKE_SCRIPT", str(script))

    # Step 1: start cycle -> stops with exit code 2 (need_input)
    rc1, res1 = _run_cli(
        [
            "cycle",
            "--state-dir",
            str(state),
            "--cwd",
            str(repo),
            "--backend",
            "fake",
            "--allow",
            "src/calc.py",
            "--audit-log-unchanged",
            "runs/test_access.log",
            "--brief",
            "Fix add() in src/calc.py",
        ],
        capsys,
    )
    assert rc1 == 2
    assert res1["state"] == "need_input"
    assert res1["native_session_id"] == "sess-worker-001"
    assert res1["last_round"]["parsed"]["question"] == "Keep int return type?"

    # Step 2: coordinator replies -> resumes exact same session -> review FAIL -> auto-fix -> review PASS!
    rc2, res2 = _run_cli(
        [
            "cycle",
            "--state-dir",
            str(state),
            "--resume-job",
            res1["job_id"],
            "--message",
            "Yes, keep int.",
            "--max-fix-rounds",
            "1",
        ],
        capsys,
    )
    assert rc2 == 0
    assert res2["state"] == "ready_for_final_review"
    assert res2["ready_for_final_review"] is True
    assert res2["native_session_id"] == "sess-worker-001"
    assert res2["rounds_count"] == 5
    assert res2["touched_files"] == ["src/calc.py"]
    assert res2["credits_summary"]["total_credits"] == pytest.approx(1.50)

    # Step 3: coordinator marks accepted
    rc3, res3 = _run_cli(
        ["accept", "--state-dir", str(state), res1["job_id"], "--note", "2nd review PASS"],
        capsys,
    )
    assert rc3 == 0
    assert res3["state"] == "accepted"


def test_cycle_hard_gate_blocked_and_mechanical_gate_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo)

    # 1. Hard gate BLOCKED -> exit 3, reviewer never called
    script_blk = tmp_path / "blocked.json"
    script_blk.write_text(
        json.dumps([
            {
                "response": "Cannot proceed.\nRELAY_STATUS: BLOCKED\nRELAY_REASON: requires frozen test set",
                "credits": 0.1,
            }
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_RELAY_FAKE_SCRIPT", str(script_blk))
    rc_b, res_b = _run_cli(
        ["cycle", "--state-dir", str(state), "--cwd", str(repo), "--backend", "fake", "--allow", "src/calc.py", "--brief", "eval"],
        capsys,
    )
    assert rc_b == 3
    assert res_b["state"] == "blocked"
    assert res_b["rounds_count"] == 1

    # 2. Worker modifies out-of-whitelist file -> exit 5 (gate_failed)
    script_scope = tmp_path / "scope.json"
    script_scope.write_text(
        json.dumps([
            {
                "writes": {"src/calc.py": "def add(a, b): return a + b\n", "README.md": "uninvited\n"},
                "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: edited",
            }
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_RELAY_FAKE_SCRIPT", str(script_scope))
    rc_s, res_s = _run_cli(
        ["cycle", "--state-dir", str(state), "--cwd", str(repo), "--backend", "fake", "--allow", "src/calc.py", "--brief", "fix"],
        capsys,
    )
    assert rc_s == 5
    assert res_s["state"] == "gate_failed"
    assert any("README.md" in v for v in res_s["last_round"]["gate"]["violations"])
    (repo / "README.md").unlink()

    # 3. Reviewer illegally edits a file even while returning PASS -> FAILS CLOSED (exit 5)!
    script_rev_write = tmp_path / "rev_write.json"
    script_rev_write.write_text(
        json.dumps([
            {
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
                "response": "Done.\nRELAY_STATUS: DONE",
            },
            {
                "writes": {"src/calc.py": "# reviewer sneaked an edit\n"},
                "response": "Looks great.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_RELAY_FAKE_SCRIPT", str(script_rev_write))
    rc_r, res_r = _run_cli(
        ["cycle", "--state-dir", str(state), "--cwd", str(repo), "--backend", "fake", "--allow", "src/calc.py", "--brief", "fix"],
        capsys,
    )
    assert rc_r == 5
    assert res_r["state"] == "gate_failed"
    assert res_r["ready_for_final_review"] is False
    assert res_r["last_review"]["gate_passed"] is False

    # 4. Worker commits illegally -> exit 5 (gate_failed)
    script_commit = tmp_path / "commit.json"
    script_commit.write_text(
        json.dumps([
            {
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b + 0\n"},
                "git_commit": "unauthorized commit",
                "response": "Committed.\nRELAY_STATUS: DONE",
            }
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_RELAY_FAKE_SCRIPT", str(script_commit))
    rc_c, res_c = _run_cli(
        ["cycle", "--state-dir", str(state), "--cwd", str(repo), "--backend", "fake", "--allow", "src/calc.py", "--brief", "fix"],
        capsys,
    )
    assert rc_c == 5
    assert res_c["state"] == "gate_failed"
    assert any("Unauthorized git commit" in v for v in res_c["last_round"]["gate"]["violations"])

    # 5. Reviewer fails repeatedly past --max-fix-rounds 0 -> exit 4 (review_failed)
    script_rf = tmp_path / "review_fail.json"
    script_rf.write_text(
        json.dumps([
            {"writes": {"src/calc.py": "def add(a, b):\n    return a * b\n"}, "response": "Done.\nRELAY_STATUS: DONE"},
            {"response": "P0: wrong operator.\nREVIEW_VERDICT: FAIL\nREVIEW_SUMMARY: used * instead of +"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_RELAY_FAKE_SCRIPT", str(script_rf))
    rc_rf, res_rf = _run_cli(
        [
            "cycle",
            "--state-dir",
            str(state),
            "--cwd",
            str(repo),
            "--backend",
            "fake",
            "--allow",
            "src/calc.py",
            "--max-fix-rounds",
            "0",
            "--brief",
            "fix",
        ],
        capsys,
    )
    assert rc_rf == 4
    assert res_rf["state"] == "review_failed"

    # 6. Readonly role passes when clean and fails closed if it edits a file
    script_ro = tmp_path / "ro.json"
    script_ro.write_text(
        json.dumps([
            {"response": "Summary.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: read-only ok"},
            {"writes": {"src/calc.py": "oops\n"}, "response": "Summary.\nRELAY_STATUS: DONE"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_RELAY_FAKE_SCRIPT", str(script_ro))
    rc_ro1, res_ro1 = _run_cli(
        ["start", "--state-dir", str(state), "--cwd", str(repo), "--backend", "fake", "--role", "readonly", "--brief", "inspect"],
        capsys,
    )
    assert rc_ro1 == 0
    assert res_ro1["state"] == "completed"
    rc_ro2, res_ro2 = _run_cli(
        ["start", "--state-dir", str(state), "--cwd", str(repo), "--backend", "fake", "--role", "readonly", "--brief", "inspect"],
        capsys,
    )
    assert rc_ro2 == 5
    assert res_ro2["state"] == "gate_failed"


def test_windows_cmd_launcher_smoke(tmp_path: Path):
    cmd = Path(__file__).resolve().parents[1] / "bin" / "agent-relay.cmd"
    if os.name != "nt" or not cmd.is_file():
        pytest.skip("Windows launcher test only applies on Windows")
    env = dict(os.environ)
    env["AGENT_RELAY_STATE_DIR"] = str(tmp_path / "state")
    r = subprocess.run(
        [str(cmd), "jobs"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
    )
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert data["active_count"] == 0
    assert data["jobs"] == []


def test_cycle_enforce_verify_autofix_exit6_and_stderr_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo)
    verify_cmd = 'python -B -c "import sys; sys.path.insert(0, \'src\'); import calc; assert calc.add(2, 3) == 5"'

    # Scenario A: Worker writes buggy code -> enforce-verify catches it -> resumes SAME worker -> fixes -> Reviewer runs once & PASS!
    script = tmp_path / "verify_fix.json"
    script.write_text(
        json.dumps([
            {
                "expect_role": "worker",
                "expect_resume": False,
                "session_id": "sess-v-001",
                "writes": {"src/calc.py": "def add(a, b):\n    return a * b\n"},
                "response": "Attempt 1.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: wrote add",
                "credits": 0.2,
            },
            {
                "expect_role": "worker",
                "expect_resume": True,
                "expect_prompt_contains": ["Mechanical pre-review verification FAILED", "AssertionError"],
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
                "response": "Fixed.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: fixed add to a + b",
                "credits": 0.15,
            },
            {
                "expect_role": "reviewer",
                "expect_resume": False,
                "response": "Looks clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
                "credits": 0.25,
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_RELAY_FAKE_SCRIPT", str(script))
    rc = cli_main([
        "cycle",
        "--state-dir",
        str(state),
        "--cwd",
        str(repo),
        "--backend",
        "fake",
        "--allow",
        "src/calc.py",
        "--verify-cmd",
        verify_cmd,
        "--enforce-verify",
        "--max-fix-rounds",
        "1",
        "--brief",
        "Fix add()",
    ])
    captured = capsys.readouterr()
    res = json.loads(captured.out)
    assert rc == 0
    assert res["state"] == "ready_for_final_review"
    assert res["rounds_count"] == 3
    assert res["last_verify"]["passed"] is True
    assert "[agent-relay] verify gate -> FAIL" in captured.err
    assert "[agent-relay] verify gate -> PASS" in captured.err

    # Scenario B: Exhausted fix budget on failing verify returns exit code 6 without invoking reviewer; --quiet silences stderr
    script2 = tmp_path / "verify_fail.json"
    script2.write_text(
        json.dumps([
            {
                "writes": {"src/calc.py": "def add(a, b):\n    return 0\n"},
                "response": "Broken.\nRELAY_STATUS: DONE",
            }
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_RELAY_FAKE_SCRIPT", str(script2))
    rc2 = cli_main([
        "cycle",
        "--quiet",
        "--state-dir",
        str(state),
        "--cwd",
        str(repo),
        "--backend",
        "fake",
        "--allow",
        "src/calc.py",
        "--verify-cmd",
        verify_cmd,
        "--enforce-verify",
        "--max-fix-rounds",
        "0",
        "--brief",
        "Fix add()",
    ])
    cap2 = capsys.readouterr()
    res2 = json.loads(cap2.out)
    assert rc2 == 6
    assert res2["state"] == "verify_failed"
    assert res2["rounds_count"] == 1
    assert res2["last_review"] is None
    assert cap2.err == ""
