"""End-to-end orchestration and CLI tests using the deterministic FakeAdapter."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from relaypass import runner as runner_mod
from relaypass.adapters import list_backends
from relaypass.cli import _emit, main as cli_main
from relaypass.core import RelayError
from relaypass.store import JobStore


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


def _make_fake_agy(tmp_path: Path) -> Path:
    body = textwrap.dedent(
        """\
        import json
        import os
        import sys
        from pathlib import Path

        args = sys.argv[1:]
        if args == ["--version"]:
            print("agy 7.8.9")
            raise SystemExit(0)
        if args == ["--help"]:
            flags = (
                "input-format output-format model effort conversation mode "
                "disable-slash-commands print-timeout sandbox settings"
            )
            print("Usage: agy " + " ".join(f"--{flag} value" for flag in flags.split()))
            raise SystemExit(0)
        if args == ["models"]:
            sys.stderr.write("Fetching available models...\\n")
            sys.stdout.write("MODEL\\tDISPLAY NAME\\nmodel-a-high\\tModel A (High)\\nmodel-b-low\\tModel B (Low)\\n")
            raise SystemExit(0)

        raw = sys.stdin.buffer.read()
        request = json.loads(raw.decode("utf-8"))
        capture = Path(os.environ["AGY_TEST_CAPTURE"])
        with capture.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"argv": args, "prompt": request["message"]["content"]}) + "\\n")
        conversation_id = args[args.index("--conversation") + 1] if "--conversation" in args else "agy-cli-session"
        events = [
            {"event": "init", "conversation_id": conversation_id, "init": {"model": "model-a-high"}},
            {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "partial"}},
            {"event": "result", "result": {
                "conversation_id": conversation_id,
                "status": "SUCCESS",
                "response": "Readonly response.\\nRELAY_STATUS: DONE\\nRELAY_SUMMARY: offline",
                "num_turns": 1,
                "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            }},
        ]
        for event in events:
            sys.stdout.write(json.dumps(event) + "\\n")
        """
    )
    if os.name == "nt":
        script = tmp_path / "fake_agy_cli.py"
        script.write_text(body, encoding="utf-8")
        executable = tmp_path / "fake_agy_cli.cmd"
        executable.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        executable = tmp_path / "fake_agy_cli"
        executable.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        executable.chmod(0o755)
    return executable


@pytest.mark.parametrize("command", ["start", "cycle"])
def test_cli_requires_backend_without_builtin_default(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    empty_cfg = tmp_path / "empty.toml"
    empty_cfg.write_text("", encoding="utf-8")
    monkeypatch.setenv("RELAYPASS_CONFIG", str(empty_cfg))

    rc, result = _run_cli(
        [command, "--config", str(empty_cfg), "--state-dir", str(tmp_path / "state"), "--cwd", str(repo), "--brief", "Fix"],
        capsys,
    )

    assert rc == 1
    assert result["error"]["code"] == "backend_required"
    assert "|".join(list_backends()) in result["error"]["message"]


def test_list_backends_includes_agy_alphabetically():
    assert list_backends() == [
        "agy",
        "claude",
        "codex",
        "copilot",
        "cursor",
        "dsh",
        "gemini",
        "grok",
        "kiro",
        "opencode",
        "qoder",
    ]


def test_cli_probe_agy_with_fake_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    executable = _make_fake_agy(tmp_path)
    monkeypatch.setenv("AGY_TEST_CAPTURE", str(tmp_path / "unused.jsonl"))

    rc, result = _run_cli(["probe", "--backend", "agy", "--binary", str(executable)], capsys)

    assert rc == 0
    probed = result["backends"]["agy"]
    assert probed["available"] is True
    assert probed["version"] == "agy 7.8.9"
    assert probed["models"] == ["model-a-high", "model-b-low"]
    assert probed["model_labels"] == {
        "model-a-high": "Model A (High)",
        "model-b-low": "Model B (Low)",
    }
    assert all("Fetching" not in model for model in probed["models"])


def test_cli_agy_readonly_start_and_reply_resume_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    empty_cfg = tmp_path / "empty.toml"
    empty_cfg.write_text("", encoding="utf-8")
    capture = tmp_path / "agy-invocations.jsonl"
    executable = _make_fake_agy(tmp_path)
    monkeypatch.setenv("RELAYPASS_CONFIG", str(empty_cfg))
    monkeypatch.setenv("AGY_TEST_CAPTURE", str(capture))

    rc_start, started = _run_cli(
        [
            "start",
            "--config",
            str(empty_cfg),
            "--state-dir",
            str(state),
            "--cwd",
            str(repo),
            "--backend",
            "agy",
            "--role",
            "readonly",
            "--model",
            "model-a-high",
            "--effort",
            "high",
            "--binary",
            str(executable),
            "--job-id",
            "agy-offline",
            "--brief",
            "Inspect the repository",
            "--quiet",
        ],
        capsys,
    )

    assert rc_start == 0
    assert started["state"] == "completed"
    assert started["native_session_id"] == "agy-cli-session"
    round_one = state / "jobs" / "agy-offline" / "rounds" / "round_01"
    assert (round_one / "agy_settings.json").is_file()

    rc_reply, replied = _run_cli(
        [
            "reply",
            "--state-dir",
            str(state),
            "agy-offline",
            "--message",
            "Continue offline",
            "--quiet",
        ],
        capsys,
    )

    assert rc_reply == 0
    assert replied["state"] == "completed"
    assert replied["native_session_id"] == "agy-cli-session"
    assert replied["rounds_count"] == 2
    assert (state / "jobs" / "agy-offline" / "rounds" / "round_02" / "agy_settings.json").is_file()
    invocations = [json.loads(line) for line in capture.read_text(encoding="utf-8").splitlines()]
    assert len(invocations) == 2
    assert "--conversation" not in invocations[0]["argv"]
    resume_argv = invocations[1]["argv"]
    assert resume_argv[resume_argv.index("--conversation") + 1] == "agy-cli-session"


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
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))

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
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script_blk))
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
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script_scope))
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
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script_rev_write))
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
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script_commit))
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
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script_rf))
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
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script_ro))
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
    cmd = Path(__file__).resolve().parents[1] / "bin" / "relaypass.cmd"
    if os.name != "nt" or not cmd.is_file():
        pytest.skip("Windows launcher test only applies on Windows")
    env = dict(os.environ)
    env["RELAYPASS_STATE_DIR"] = str(tmp_path / "state")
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


def test_windows_cmd_launcher_ignores_shadowing_cwd_package(tmp_path: Path):
    cmd = Path(__file__).resolve().parents[1] / "bin" / "relaypass.cmd"
    if os.name != "nt" or not cmd.is_file():
        pytest.skip("Windows launcher test only applies on Windows")
    shadow_cwd = tmp_path / "shadow workspace"
    shadow_package = shadow_cwd / "relaypass"
    shadow_package.mkdir(parents=True)
    (shadow_package / "__init__.py").write_text("raise RuntimeError('shadow package imported')\n", encoding="utf-8")
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["RELAYPASS_PYTHON"] = sys.executable

    result = subprocess.run(
        [str(cmd), "--version"],
        cwd=shadow_cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("relaypass ")
    assert "shadow package imported" not in result.stderr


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
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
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
    assert "[relaypass] verify gate -> FAIL" in captured.err
    assert "[relaypass] verify gate -> PASS" in captured.err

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
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script2))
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


@pytest.mark.parametrize("use_profile", [False, True], ids=["cli-no-review", "profile-review-false"])
def test_cycle_without_review_runs_verify_autofix_and_completes(
    use_profile: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo)
    verify_cmd = 'python -B -c "import sys; sys.path.insert(0, \'src\'); import calc; assert calc.add(2, 3) == 5"'
    script = tmp_path / "verify_without_review.json"
    script.write_text(
        json.dumps([
            {
                "expect_role": "worker",
                "expect_resume": False,
                "session_id": "sess-no-review",
                "writes": {"src/calc.py": "def add(a, b):\n    return a * b\n"},
                "response": "Attempt 1.\nRELAY_STATUS: DONE",
            },
            {
                "expect_role": "worker",
                "expect_resume": True,
                "expect_prompt_contains": ["Mechanical pre-review verification FAILED", "AssertionError"],
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
                "response": "Fixed.\nRELAY_STATUS: DONE",
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    review_calls: list[dict] = []
    monkeypatch.setattr(runner_mod, "review_job", lambda *args, **kwargs: review_calls.append(kwargs))

    review_args = ["--no-review"]
    if use_profile:
        cfg = tmp_path / "no_review.toml"
        cfg.write_text("[defaults]\nreview = false\n", encoding="utf-8")
        review_args = ["--config", str(cfg)]

    rc, result = _run_cli(
        [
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
            "1",
            "--brief",
            "Fix add()",
            *review_args,
        ],
        capsys,
    )

    assert rc == 0
    assert result["state"] == "completed"
    assert result["rounds_count"] == 2
    assert result["last_verify"]["passed"] is True
    assert result["last_review"] is None
    assert review_calls == []
    assert JobStore(state).load_job(result["job_id"])["review"] is False


def test_resume_cycle_remembers_no_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo)
    script = tmp_path / "pause_no_review.json"
    script.write_text(
        json.dumps([
            {
                "session_id": "sess-paused-no-review",
                "response": "Question?\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: proceed?",
            }
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    rc, paused = _run_cli(
        [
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
            "--no-review",
            "--brief",
            "Fix add()",
        ],
        capsys,
    )
    assert rc == 2
    assert paused["state"] == "need_input"
    assert JobStore(state).load_job(paused["job_id"])["review"] is False

    resume_script = tmp_path / "resume_no_review.json"
    resume_script.write_text(
        json.dumps([
            {
                "expect_role": "worker",
                "expect_resume": True,
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
                "response": "Done.\nRELAY_STATUS: DONE",
            }
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(resume_script))
    review_calls: list[dict] = []
    monkeypatch.setattr(runner_mod, "review_job", lambda *args, **kwargs: review_calls.append(kwargs))

    rc2, result = _run_cli(
        [
            "cycle",
            "--quiet",
            "--state-dir",
            str(state),
            "--resume-job",
            paused["job_id"],
            "--message",
            "Proceed.",
        ],
        capsys,
    )

    assert rc2 == 0
    assert result["state"] == "completed"
    assert result["rounds_count"] == 2
    assert result["last_review"] is None
    assert review_calls == []
    assert JobStore(state).load_job(paused["job_id"])["review"] is False


def test_brief_file_utf8_bom_is_stripped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    brief_file = tmp_path / "brief.txt"
    brief_file.write_bytes(b"\xef\xbb\xbfFix add()\n")
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: ok"}),
    )

    rc, result = _run_cli(
        [
            "start",
            "--quiet",
            "--state-dir",
            str(state),
            "--cwd",
            str(repo),
            "--backend",
            "fake",
            "--brief-file",
            str(brief_file),
        ],
        capsys,
    )

    assert rc == 0
    brief = JobStore(state).load_job(result["job_id"])["brief"]
    assert brief == "Fix add()"
    assert not brief.startswith("\ufeff")


def test_utf8_json_output_under_restricted_encoding_streams(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # _emit alone under a strict cp1252 stream (no main() reconfigure) falls back to UTF-8 bytes.
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    _emit({"msg": "中文摘要 😀"})
    assert json.loads(raw.getvalue().decode("utf-8")) == {"msg": "中文摘要 😀"}

    # main() under cp936-style piped streams (Windows without -X utf8) still emits valid UTF-8 JSON.
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({
            "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
            "response": "完成 😀\nRELAY_STATUS: DONE\nRELAY_SUMMARY: 修好了 😀",
        }),
    )
    out_raw, err_raw = io.BytesIO(), io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(out_raw, encoding="cp936"))
    monkeypatch.setattr(sys, "stderr", io.TextIOWrapper(err_raw, encoding="cp936"))
    rc = cli_main([
        "start",
        "--state-dir",
        str(tmp_path / "state"),
        "--cwd",
        str(repo),
        "--backend",
        "fake",
        "--allow",
        "src/calc.py",
        "--brief",
        "修复 😀 add()",
    ])
    assert rc == 0
    out = json.loads(out_raw.getvalue().decode("utf-8"))
    assert out["state"] == "awaiting_review"
    assert out["last_round"]["parsed"]["summary"] == "修好了 😀"
    assert "[relaypass]" in err_raw.getvalue().decode("utf-8")


def test_post_round_failures_mark_job_error_and_release_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({
            "session_id": "sess-1",
            "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: ok",
        }),
    )
    real_capture = runner_mod.capture_snapshot

    def run_flaky(label: str, call) -> None:
        store = JobStore(tmp_path / f"state-{label}")
        jid = f"job-{label}"
        if label != "start":
            monkeypatch.setattr(runner_mod, "capture_snapshot", real_capture)
            runner_mod.start_job(store, cwd=repo, brief="Fix", backend="fake", job_id=jid, allow_globs=["src/calc.py"], quiet=True)
        seen = {"n": 0}

        def flaky_capture(cwd, **kwargs):
            seen["n"] += 1
            if seen["n"] >= 2:
                raise RuntimeError("git status exploded")
            return real_capture(cwd, **kwargs)

        monkeypatch.setattr(runner_mod, "capture_snapshot", flaky_capture)
        with pytest.raises(RuntimeError, match="git status exploded"):
            call(store, jid)
        job = store.load_job(jid)
        assert job["state"] == "error"
        assert job["last_error"] == {"code": "unexpected_error", "message": "git status exploded", "details": {}}
        assert store.get_active_slot(jid) is None
        assert not store.lock_path.exists()

    run_flaky("start", lambda store, jid: runner_mod.start_job(store, cwd=repo, brief="Fix", backend="fake", job_id=jid, quiet=True))
    run_flaky("reply", lambda store, jid: runner_mod.reply_job(store, job_id=jid, message="continue", quiet=True))
    run_flaky("review", lambda store, jid: runner_mod.review_job(store, job_id=jid, quiet=True))


def test_start_job_cleans_up_fresh_worktree_only_when_job_record_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", json.dumps({"response": "Done.\nRELAY_STATUS: DONE"}))

    # create_job fails after the worktree was made: the orphaned worktree must be removed.
    broken_store = JobStore(tmp_path / "state")
    worktree_path = broken_store.root / "worktrees" / "wt-fail"

    def broken_create(job_data):
        raise RuntimeError("disk full")

    monkeypatch.setattr(broken_store, "create_job", broken_create)
    with pytest.raises(RuntimeError, match="disk full"):
        runner_mod.start_job(broken_store, cwd=repo, brief="Fix", backend="fake", job_id="wt-fail", use_worktree=True, quiet=True)
    assert not worktree_path.exists()
    assert broken_store.get_active_slot("wt-fail") is None

    # Adapter failure after the job record exists: keep the worktree so cancel/revert can clean it up.
    store = JobStore(tmp_path / "state")
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", json.dumps({"raise_error": ["adapter_crashed", "boom"]}))
    with pytest.raises(RelayError) as exc:
        runner_mod.start_job(store, cwd=repo, brief="Fix", backend="fake", job_id="wt-crash", use_worktree=True, quiet=True)
    assert exc.value.code == "adapter_crashed"
    job = store.load_job("wt-crash")
    assert job["state"] == "error" and job["last_error"]["code"] == "adapter_crashed"
    assert Path(job["worktree_path"]).is_dir()
    runner_mod.cancel_job(store, job_id="wt-crash", reason="cleanup")
    assert not Path(job["worktree_path"]).exists()


def test_reply_and_review_revalidate_job_state_under_their_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", json.dumps({"session_id": "sess-1", "response": "Done.\nRELAY_STATUS: DONE"}))
    jid = runner_mod.start_job(store, cwd=repo, brief="Fix", backend="fake", job_id="j-race", quiet=True)["job_id"]

    real_acquire = store.acquire_slot

    def acquire_after_concurrent_cancel(job_id, **kwargs):
        # Interleaving: the round already loaded an 'awaiting_review' job, then a cancel finalizes it
        # before the round takes its slot. The round must not run and later overwrite 'cancelled'.
        runner_mod.cancel_job(store, job_id=jid, reason="user aborted")
        return real_acquire(job_id, **kwargs)

    for call in (
        lambda: runner_mod.reply_job(store, job_id=jid, message="continue", quiet=True),
        lambda: runner_mod.review_job(store, job_id=jid, quiet=True),
    ):
        monkeypatch.setattr(store, "acquire_slot", acquire_after_concurrent_cancel)
        with pytest.raises(RelayError) as exc:
            call()
        assert exc.value.code == "job_terminal"
        assert store.load_job(jid)["state"] == "cancelled"
        assert store.get_active_slot(jid) is None


def test_invalid_cli_args_return_exit1_json_invalid_args_not_exit2(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    bad_argvs = [
        [],  # missing subcommand
        ["start", "--brief", "x"],  # missing required --cwd
        ["cycle", "--cwd", str(tmp_path), "--brief", "x", "--bogus"],  # unknown flag
        ["cycle", "--cwd", str(tmp_path), "--brief", "x", "--max-fix-rounds", "abc"],  # bad int
        ["jobs", "--limit", "abc"],
        ["cycle", "--cwd", str(tmp_path), "--brief", "x", "--timeout", "0"],
        ["cycle", "--cwd", str(tmp_path), "--brief", "x", "--timeout", "-1"],
        ["cycle", "--cwd", str(tmp_path), "--brief", "x", "--max-output-tokens", "0"],
        ["cycle", "--cwd", str(tmp_path), "--brief", "x", "--max-output-tokens", "-1"],
        ["cycle", "--cwd", str(tmp_path), "--brief", "x", "--max-fix-rounds", "-1"],
        ["cycle", "--cwd", str(tmp_path), "--brief", "x", "--max-model-request-retries", "-1"],
        ["jobs", "--max-concurrent", "0"],
        ["jobs", "--limit", "0"],
        ["jobs", "--limit", "-1"],
        ["status"],  # missing positional job_id
    ]
    for argv in bad_argvs:
        rc, res = _run_cli(argv, capsys)
        assert rc == 1, (argv, rc)
        assert res["error"]["code"] == "invalid_args", (argv, res)


def test_pretty_flag_controls_compact_vs_indented_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    state = str(tmp_path / "state")
    rc = cli_main(["jobs", "--state-dir", state])
    compact = capsys.readouterr().out
    assert rc == 0
    assert len(compact.strip().splitlines()) == 1
    assert json.loads(compact)["jobs"] == []

    rc = cli_main(["jobs", "--state-dir", state, "--pretty"])
    pretty = capsys.readouterr().out
    assert rc == 0
    assert len(pretty.splitlines()) > 1
    assert '\n  "' in pretty
    assert json.loads(pretty) == json.loads(compact)


def test_no_allow_commit_overrides_toml_allow_commit_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    cfg = tmp_path / "allow_commit.toml"
    cfg.write_text("[defaults]\nallow_commit = true\n", encoding="utf-8")
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({
            "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
            "git_commit": "worker commit",
            "response": "Done.\nRELAY_STATUS: DONE",
        }),
    )

    def run_start(label: str, extra: list[str]) -> tuple[int, dict]:
        repo = tmp_path / f"repo-{label}"
        _init_repo(repo)
        return _run_cli(
            [
                "start",
                "--quiet",
                "--config",
                str(cfg),
                "--state-dir",
                str(tmp_path / f"state-{label}"),
                "--cwd",
                str(repo),
                "--backend",
                "fake",
                "--allow",
                "src/calc.py",
                "--brief",
                "Fix add()",
            ]
            + extra,
            capsys,
        )

    # TOML allow_commit = true alone permits the commit.
    rc1, res1 = run_start("a", [])
    assert rc1 == 0
    assert res1["state"] == "awaiting_review"

    # Explicit --no-allow-commit must override the TOML true and fail closed.
    rc2, res2 = run_start("b", ["--no-allow-commit"])
    assert rc2 == 5
    assert res2["state"] == "gate_failed"
    assert any("Unauthorized git commit" in v for v in res2["last_round"]["gate"]["violations"])


def test_resume_cycle_no_enforce_verify_overrides_job_stored_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo)
    failing_verify = 'python -B -c "import sys; sys.exit(1)"'

    def start_paused_job(script_name: str) -> dict:
        script = tmp_path / script_name
        script.write_text(
            json.dumps([{
                "session_id": "sess-ovr-001",
                "response": "Question?\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: proceed?",
            }]),
            encoding="utf-8",
        )
        monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
        rc, res = _run_cli(
            [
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
                failing_verify,
                "--enforce-verify",
                "--brief",
                "Fix add()",
            ],
            capsys,
        )
        assert rc == 2
        assert res["state"] == "need_input"
        assert JobStore(state).load_job(res["job_id"])["enforce_verify"] is True
        return res

    resume_script = tmp_path / "resume_ok.json"
    resume_script.write_text(
        json.dumps([
            {
                "expect_role": "worker",
                "expect_resume": True,
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
                "response": "Done.\nRELAY_STATUS: DONE",
            },
            {
                "expect_role": "reviewer",
                "expect_resume": False,
                "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
            },
        ]),
        encoding="utf-8",
    )

    # Explicit --no-enforce-verify beats the job's stored enforce_verify=True: verify gate skipped.
    res1 = start_paused_job("pause1.json")
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(resume_script))
    rc2, res2 = _run_cli(
        [
            "cycle",
            "--quiet",
            "--state-dir",
            str(state),
            "--resume-job",
            res1["job_id"],
            "--message",
            "Yes, proceed.",
            "--no-enforce-verify",
            "--max-fix-rounds",
            "0",
        ],
        capsys,
    )
    assert rc2 == 0
    assert res2["state"] == "ready_for_final_review"
    assert res2["last_verify"] is None

    # Without an explicit flag, the job's stored enforce_verify=True still runs the (failing) verify gate.
    res3 = start_paused_job("pause2.json")
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps([{
            "expect_resume": True,
            "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        }]),
    )
    rc4, res4 = _run_cli(
        [
            "cycle",
            "--quiet",
            "--state-dir",
            str(state),
            "--resume-job",
            res3["job_id"],
            "--message",
            "Yes, proceed.",
            "--max-fix-rounds",
            "0",
        ],
        capsys,
    )
    assert rc4 == 6
    assert res4["state"] == "verify_failed"
    assert res4["last_verify"]["passed"] is False


def test_verify_gate_holds_admin_job_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    # A script FILE advances its cursor per round; an inline list would replay step 0 forever.
    script = tmp_path / "verify_slot.json"
    script.write_text(
        json.dumps([
            {"expect_role": "worker", "response": "Done.\nRELAY_STATUS: DONE"},
            {"expect_role": "reviewer", "response": "Clean.\nREVIEW_VERDICT: PASS"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    seen = {}
    real_verify = runner_mod.run_verify_commands

    def guarded_verify(cwd, cmds, **kwargs):
        seen["slot"] = store.get_active_slot("j-verify-slot")
        return real_verify(cwd, cmds, **kwargs)

    monkeypatch.setattr(runner_mod, "run_verify_commands", guarded_verify)
    result = runner_mod.run_cycle(
        store,
        cwd=repo,
        brief="Fix add()",
        backend="fake",
        job_id="j-verify-slot",
        verify_cmds=['python -B -c "pass"'],
        enforce_verify=True,
        quiet=True,
    )

    assert result["state"] == "ready_for_final_review"
    assert seen["slot"] is not None and seen["slot"]["role"] == "admin"
    assert store.get_active_slot("j-verify-slot") is None


def test_cli_resume_defers_max_fix_rounds_unless_explicitly_overridden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    captured: list[int | None] = []

    def fake_run_cycle(store, **kwargs):
        captured.append(kwargs["max_fix_rounds"])
        return {"state": "awaiting_review"}

    monkeypatch.setattr("relaypass.cli.run_cycle", fake_run_cycle)
    base = ["cycle", "--state-dir", str(tmp_path / "state"), "--resume-job", "job-1", "--message", "continue"]

    rc, _ = _run_cli(base, capsys)
    assert rc == 0
    rc_override, _ = _run_cli(base + ["--max-fix-rounds", "0"], capsys)
    assert rc_override == 0
    assert captured == [None, 0]


def test_resume_cycle_reuses_stored_reviewer_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({
            "session_id": "sess-settings",
            "response": "Question?\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: proceed?",
        }),
    )
    paused = runner_mod.run_cycle(
        store,
        cwd=repo,
        brief="Fix add()",
        backend="fake",
        job_id="j-settings",
        reviewer_backend="fake",
        reviewer_model="stored-reviewer",
        reviewer_effort="medium",
        max_fix_rounds=3,
        quiet=True,
    )
    assert paused["state"] == "need_input"
    stored = store.load_job("j-settings")
    assert stored["reviewer_backend"] == "fake"
    assert stored["reviewer_model"] == "stored-reviewer"
    assert stored["reviewer_effort"] == "medium"
    assert stored["max_fix_rounds"] == 3

    resume_script = tmp_path / "resume_settings.json"
    resume_script.write_text(
        json.dumps([
            {
                "expect_role": "worker",
                "expect_resume": True,
                "response": "Done.\nRELAY_STATUS: DONE",
            },
            {
                "expect_role": "reviewer",
                "expect_resume": False,
                "response": "Clean.\nREVIEW_VERDICT: PASS",
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(resume_script))
    result = runner_mod.run_cycle(
        store, resume_job_id="j-settings", reply_message="Proceed", quiet=True
    )

    assert result["state"] == "ready_for_final_review"
    assert result["last_review"]["backend"] == "fake"
    assert result["last_review"]["model"] == "stored-reviewer"
    assert result["last_review"]["effort"] == "medium"
    assert store.load_job("j-settings")["max_fix_rounds"] == 3


def test_parallel_disjoint_worker_peer_edits_never_fail_or_get_reverted_by_our_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "src" / "peer.py").write_text("p = 0\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "peer file"], check=True, capture_output=True)

    store = JobStore(tmp_path / "state")
    script = tmp_path / "script.json"
    script.write_text(
        json.dumps([
            {
                "writes": {
                    "src/calc.py": "def add(a, b):\n    return a + b\n",
                    "src/peer.py": "p = 1\n",  # concurrent peer worker's legitimate edit
                },
                "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: fixed add",
            },
            {
                "writes": {
                    "src/calc.py": "def add(a, b):\n    return a + b + 0\n",
                    "src/peer.py": "p = 2\n",
                },
                "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: second job",
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))

    store.acquire_slot("peer-worker", cwd=repo, role="worker", allow_globs=["src/peer.py"])
    try:
        payload = runner_mod.start_job(
            store, cwd=repo, brief="Fix add", backend="fake", allow_globs=["src/calc.py"], quiet=True
        )
        assert payload["state"] == "awaiting_review"
        assert payload["touched_files"] == ["src/calc.py"]
        assert payload["last_round"]["gate"]["passed"] is True
        # The peer's edit stays in place: neither claimed nor reverted by our job.
        assert (repo / "src" / "peer.py").read_text(encoding="utf-8") == "p = 1\n"
    finally:
        store.release_slot("peer-worker", pid=os.getpid())

    # Without a live peer slot the identical out-of-scope write fails the gate as before.
    payload2 = runner_mod.start_job(
        store, cwd=repo, brief="Fix add again", backend="fake", allow_globs=["src/calc.py"], quiet=True
    )
    assert payload2["state"] == "gate_failed"
    assert "src/peer.py" in payload2["touched_files"]
    assert any("whitelist: src/peer.py" in v for v in payload2["last_round"]["gate"]["violations"])


def test_failed_round_preserves_session_and_partial_edits_for_resume_and_revert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    partial_content = "def add(a, b):\n    return a + b  # partial edit before crash\n"
    fail_step = {
        "session_id": "sess-1",
        "writes": {"src/calc.py": partial_content},
        "raise_error": ["qoder_output_truncated", "output truncated mid tool call"],
        "error_details": {"native_session_id": "sess-1"},
    }

    def start_failing(jid: str, script_name: str, **kwargs) -> dict:
        # Reset to a clean HEAD so each failed round produces a real partial-edit delta.
        (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        extra = repo / "src" / "extra.py"
        if extra.exists():
            extra.unlink()
        script = tmp_path / script_name
        script.write_text(json.dumps([fail_step]), encoding="utf-8")
        monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
        with pytest.raises(RelayError) as exc:
            runner_mod.start_job(
                store,
                cwd=repo,
                brief="Fix add()",
                backend="fake",
                job_id=jid,
                allow_globs=["src/calc.py", "src/extra.py"],
                quiet=True,
                **kwargs,
            )
        assert exc.value.code == "qoder_output_truncated"
        job = store.load_job(jid)
        assert job["state"] == "error"
        assert job["native_session_id"] == "sess-1"
        assert job["touched_files"] == ["src/calc.py"]
        assert job["last_error"]["code"] == "qoder_output_truncated"
        assert store.get_active_slot(jid) is None
        return job

    # 1. revert on the 'error' job undoes the partial edit made before the crash.
    start_failing("j-revert", "fail_revert.json")
    assert (repo / "src" / "calc.py").read_text(encoding="utf-8") == partial_content
    rev = runner_mod.revert_job(store, job_id="j-revert", reason="cleanup partial edits")
    assert rev["state"] == "reverted"
    assert "src/calc.py" in rev["revert"]["restored"]
    assert "return a - b" in (repo / "src" / "calc.py").read_text(encoding="utf-8")

    # 2. reply_job resumes the 'error' job in its preserved session and carries the partial edit
    #    into cumulative touched_files alongside the new edit.
    start_failing("j-reply", "fail_reply.json")
    resume_script = tmp_path / "resume_reply.json"
    resume_script.write_text(
        json.dumps([{
            "expect_role": "worker",
            "expect_resume": True,
            "writes": {"src/extra.py": "x = 1\n"},
            "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: finished incrementally",
        }]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(resume_script))
    res = runner_mod.reply_job(store, job_id="j-reply", message="continue with smaller edits", quiet=True)
    assert res["state"] == "awaiting_review"
    assert res["native_session_id"] == "sess-1"
    assert res["touched_files"] == ["src/calc.py", "src/extra.py"]
    assert res["last_error"] is None

    # 3. run_cycle(resume_job_id=...) resumes the 'error' job and proceeds into independent review.
    start_failing("j-cycle", "fail_cycle.json")
    cycle_script = tmp_path / "resume_cycle.json"
    cycle_script.write_text(
        json.dumps([
            {
                "expect_role": "worker",
                "expect_resume": True,
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
                "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: completed the fix",
            },
            {
                "expect_role": "reviewer",
                "expect_resume": False,
                "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(cycle_script))
    res_c = runner_mod.run_cycle(
        store, resume_job_id="j-cycle", reply_message="continue with smaller edits", quiet=True, max_fix_rounds=0
    )
    assert res_c["state"] == "ready_for_final_review"
    assert res_c["native_session_id"] == "sess-1"
    assert res_c["touched_files"] == ["src/calc.py"]
    assert res_c["rounds_count"] == 2

    # 4. Worktree mode: a failed round still exports changes.patch covering the partial edit.
    job_wt = start_failing("j-wt", "fail_wt.json", use_worktree=True)
    assert job_wt["patch_path"] and Path(job_wt["patch_path"]).is_file()
    assert "+    return a + b  # partial edit before crash" in Path(job_wt["patch_path"]).read_text(encoding="utf-8")
    runner_mod.cancel_job(store, job_id="j-wt", reason="cleanup")


def test_revert_with_skipped_files_is_incomplete(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    store.create_job({
        "job_id": "j-incomplete",
        "state": "error",
        "cwd": str(repo),
        "role": "worker",
        "backend": "fake",
        "model": "fake-worker",
        "effort": "high",
        "touched_files": ["src/calc.py"],
        "initial_snapshot": {
            "files": {"src/calc.py": {"status": " M", "exists": True, "sha256": "old"}}
        },
        "rounds": [],
    })

    rc, result = _run_cli(["revert", "--state-dir", str(tmp_path / "state"), "j-incomplete"], capsys)

    assert rc == 5
    assert result["state"] == "revert_incomplete"
    assert result["revert"]["restored"] == []
    assert result["revert"]["skipped"] == ["src/calc.py (pre-existing dirty file without backup)"]
    assert "revert_incomplete" not in runner_mod.TERMINAL_STATES


def test_keyboard_interrupt_records_partial_edits_and_marks_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    from relaypass.adapters.fake import FakeAdapter

    def interrupt_round(self, **kwargs):
        (kwargs["cwd"] / "src" / "calc.py").write_text(
            "def add(a, b):\n    return a + b  # interrupted\n", encoding="utf-8"
        )
        raise KeyboardInterrupt

    # Patch the class: patching the shared adapter INSTANCE would make monkeypatch restore the
    # bound method as a permanent instance attribute that shadows later class-level patches.
    monkeypatch.setattr(FakeAdapter, "run_round", interrupt_round)
    with pytest.raises(KeyboardInterrupt):
        runner_mod.start_job(
            store,
            cwd=repo,
            brief="Fix add()",
            backend="fake",
            job_id="j-interrupt",
            allow_globs=["src/calc.py"],
            quiet=True,
        )

    job = store.load_job("j-interrupt")
    assert job["state"] == "error"
    assert job["touched_files"] == ["src/calc.py"]
    assert job["last_error"]["code"] == "unexpected_error"
    assert store.get_active_slot("j-interrupt") is None


def test_failed_reply_round_records_partial_edits_and_keeps_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    script = tmp_path / "reply_crash.json"
    script.write_text(
        json.dumps([
            {
                "session_id": "sess-2",
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
                "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: first edit",
            },
            {
                "expect_resume": True,
                "writes": {"src/extra.py": "x = 1\n"},
                "raise_error": ["qoder_nonzero_exit", "upstream crashed"],
                "error_details": {"native_session_id": "sess-2"},
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    jid = runner_mod.start_job(
        store, cwd=repo, brief="Fix add()", backend="fake", allow_globs=["src/calc.py", "src/extra.py"], quiet=True
    )["job_id"]
    with pytest.raises(RelayError) as exc:
        runner_mod.reply_job(store, job_id=jid, message="also add extra.py", quiet=True)
    assert exc.value.code == "qoder_nonzero_exit"
    job = store.load_job(jid)
    assert job["state"] == "error"
    assert job["native_session_id"] == "sess-2"
    assert job["touched_files"] == ["src/calc.py", "src/extra.py"]

    rev = runner_mod.revert_job(store, job_id=jid, reason="cleanup")
    assert "src/calc.py" in rev["revert"]["restored"]
    assert "src/extra.py" in rev["revert"]["deleted"]
    assert "return a - b" in (repo / "src" / "calc.py").read_text(encoding="utf-8")
    assert not (repo / "src" / "extra.py").exists()


def test_cli_max_output_tokens_and_retries_flags_persist_on_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"session_id": "sess-flags", "response": "Done.\nRELAY_STATUS: DONE"}),
    )
    base_argv = [
        "start",
        "--quiet",
        "--state-dir",
        str(state),
        "--cwd",
        str(repo),
        "--backend",
        "fake",
        "--brief",
        "Fix add()",
    ]
    rc, res = _run_cli(base_argv + ["--max-output-tokens", "8192", "--max-model-request-retries", "0"], capsys)
    assert rc == 0
    job = JobStore(state).load_job(res["job_id"])
    assert job["max_output_tokens"] == 8192
    assert job["max_model_request_retries"] == 0

    # Defaults stay None (no hardcoded personal budget) and TOML values flow through when flags are absent.
    rc2, res2 = _run_cli(base_argv, capsys)
    assert rc2 == 0
    job2 = JobStore(state).load_job(res2["job_id"])
    assert job2["max_output_tokens"] is None
    assert job2["max_model_request_retries"] is None

    cfg = tmp_path / "tokens.toml"
    cfg.write_text("[defaults]\nmax_output_tokens = 4096\nmax_model_request_retries = 3\n", encoding="utf-8")
    rc3, res3 = _run_cli(base_argv + ["--config", str(cfg)], capsys)
    assert rc3 == 0
    job3 = JobStore(state).load_job(res3["job_id"])
    assert job3["max_output_tokens"] == 4096
    assert job3["max_model_request_retries"] == 3


def test_failed_reviewer_round_never_overwrites_worker_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    script = tmp_path / "rev_crash.json"
    script.write_text(
        json.dumps([
            {"session_id": "worker-session", "response": "Done.\nRELAY_STATUS: DONE"},
            {
                "expect_role": "reviewer",
                "expect_resume": False,
                "raise_error": ["qoder_nonzero_exit", "reviewer crashed"],
                "error_details": {"native_session_id": "reviewer-session"},
            },
            {
                "expect_role": "worker",
                "expect_resume": True,
                "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: continued in worker session",
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    jid = runner_mod.start_job(store, cwd=repo, brief="Fix", backend="fake", job_id="j-rev", quiet=True)["job_id"]
    with pytest.raises(RelayError) as exc:
        runner_mod.review_job(store, job_id=jid, quiet=True)
    assert exc.value.code == "qoder_nonzero_exit"
    job = store.load_job(jid)
    assert job["state"] == "error"
    assert job["native_session_id"] == "worker-session"

    # The worker can still resume its own session after the reviewer crash.
    res = runner_mod.reply_job(store, job_id=jid, message="continue", quiet=True)
    assert res["state"] == "awaiting_review"
    assert res["native_session_id"] == "worker-session"


def test_mark_error_respects_adapter_validated_session_details(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")

    # Explicit native_session_id=None (adapter rejected the malformed ID) must NOT fall back
    # to the unvalidated parsed.session_id, and must keep the existing valid worker session.
    script = tmp_path / "malformed.json"
    script.write_text(
        json.dumps([
            {"session_id": "worker-session", "response": "Done.\nRELAY_STATUS: DONE"},
            {
                "expect_resume": True,
                "raise_error": ["qoder_nonzero_exit", "boom"],
                "error_details": {"native_session_id": None, "parsed": {"session_id": "not-a-uuid"}},
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    jid = runner_mod.start_job(store, cwd=repo, brief="Fix", backend="fake", job_id="j-mal", quiet=True)["job_id"]
    with pytest.raises(RelayError):
        runner_mod.reply_job(store, job_id=jid, message="continue", quiet=True)
    job = store.load_job(jid)
    assert job["state"] == "error"
    assert job["native_session_id"] == "worker-session"

    # A fresh job with a malformed explicit-None session stays unresumable (None), not 'not-a-uuid'.
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({
            "raise_error": ["qoder_nonzero_exit", "boom"],
            "error_details": {"native_session_id": None, "parsed": {"session_id": "not-a-uuid"}},
        }),
    )
    with pytest.raises(RelayError):
        runner_mod.start_job(store, cwd=repo, brief="Fix", backend="fake", job_id="j-mal2", quiet=True)
    assert store.load_job("j-mal2")["native_session_id"] is None

    # Adapters that only expose parsed.session_id (no explicit key) still record it.
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({
            "raise_error": ["adapter_crashed", "boom"],
            "error_details": {"parsed": {"session_id": "sess-parsed"}},
        }),
    )
    with pytest.raises(RelayError):
        runner_mod.start_job(store, cwd=repo, brief="Fix", backend="fake", job_id="j-parsed", quiet=True)
    assert store.load_job("j-parsed")["native_session_id"] == "sess-parsed"


def test_review_round_receives_stored_token_and_retry_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from relaypass.adapters.fake import FakeAdapter

    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    script = tmp_path / "limits.json"
    script.write_text(
        json.dumps([
            {"expect_role": "worker", "response": "Done.\nRELAY_STATUS: DONE"},
            {"expect_role": "reviewer", "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))

    captured: list[dict] = []
    orig_run_round = FakeAdapter.run_round

    def spy(self, **kwargs):
        captured.append(kwargs)
        return orig_run_round(self, **kwargs)

    monkeypatch.setattr(FakeAdapter, "run_round", spy)
    jid = runner_mod.start_job(
        store,
        cwd=repo,
        brief="Fix",
        backend="fake",
        quiet=True,
        max_output_tokens=4096,
        max_model_request_retries=2,
    )["job_id"]
    res = runner_mod.review_job(store, job_id=jid, quiet=True)
    assert res["state"] == "ready_for_final_review"
    assert len(captured) == 2
    for kwargs in captured:
        assert kwargs["max_output_tokens"] == 4096
        assert kwargs["max_model_request_retries"] == 2


def test_reply_and_review_cannot_launder_prior_violations_and_allow_clean_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Case A: forbidden edit persists across reply -> STILL gate_failed; review_job refuses gate_failed;
    # unrelated human edit between rounds does NOT trigger false positives; exact byte restore PASSES!
    repo = tmp_path / "repo"
    _init_repo(repo)
    subprocess.run(["git", "-C", str(repo), "config", "core.autocrlf", "false"], check=True, capture_output=True)
    (repo / "secret.txt").write_bytes(b"orig\n")
    (repo / "notes.md").write_bytes(b"v1\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "add files"], check=True, capture_output=True)

    store = JobStore(tmp_path / "state")
    script = tmp_path / "launder.json"
    script.write_text(
        json.dumps([
            {"session_id": "s-l1", "writes": {"secret.txt": "PWNED\n"}, "response": "r1\nRELAY_STATUS: DONE"},
            {"expect_resume": True, "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"}, "response": "r2\nRELAY_STATUS: DONE"},
            {"expect_resume": True, "writes": {"secret.txt": "orig\n"}, "response": "r3\nRELAY_STATUS: DONE"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))

    r1 = runner_mod.start_job(
        store, cwd=repo, brief="Fix", backend="fake", job_id="j-l1",
        allow_globs=["src/**"], deny_globs=["secret.txt"], quiet=True,
    )
    assert r1["state"] == "gate_failed"

    with pytest.raises(RelayError) as exc_rev:
        runner_mod.review_job(store, job_id="j-l1", quiet=True)
    assert exc_rev.value.code == "job_gate_failed"

    # Unrelated human edit between rounds must not be attributed to the worker.
    (repo / "notes.md").write_bytes(b"human edit\n")

    # Round 2 touches only allowed src/calc.py while secret.txt remains PWNED -> still gate_failed!
    r2 = runner_mod.reply_job(store, job_id="j-l1", message="continue", quiet=True)
    assert r2["state"] == "gate_failed"
    assert any("secret.txt" in v for v in r2["last_round"]["gate"]["violations"])
    assert "notes.md" not in r2["touched_files"]

    # Round 3 restores secret.txt to exact initial bytes -> passes cleanly!
    r3 = runner_mod.reply_job(store, job_id="j-l1", message="restore secret.txt", quiet=True)
    assert r3["state"] == "awaiting_review"
    assert r3["last_round"]["gate"]["violations"] == []
    assert r3["touched_files"] == ["src/calc.py"]

    # Case B: unauthorized git commit in round 1 cannot be laundered by round 2 reply,
    # and revert reports revert_incomplete instead of silently claiming reverted.
    repo2 = tmp_path / "repo2"
    _init_repo(repo2)
    script2 = tmp_path / "commit_launder.json"
    script2.write_text(
        json.dumps([
            {"session_id": "s-c1", "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"}, "git_commit": "sneaky", "response": "r1\nRELAY_STATUS: DONE"},
            {"expect_resume": True, "response": "r2\nRELAY_STATUS: DONE"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script2))
    c1 = runner_mod.start_job(store, cwd=repo2, brief="Fix", backend="fake", job_id="j-c1", allow_globs=["src/**"], quiet=True)
    assert c1["state"] == "gate_failed"
    c2 = runner_mod.reply_job(store, job_id="j-c1", message="noop", quiet=True)
    assert c2["state"] == "gate_failed"
    assert any("HEAD" in v for v in c2["last_round"]["gate"]["violations"])

    rev = runner_mod.revert_job(store, job_id="j-c1", reason="cleanup")
    assert rev["state"] == "revert_incomplete"
    assert any("HEAD changed since job start" in s for s in rev["revert"]["skipped"])


def test_human_git_ops_during_clean_need_input_do_not_poison_reply_but_worker_commit_still_caught(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    script = tmp_path / "human_git_ops.json"
    script.write_text(
        json.dumps([
            {
                "session_id": "s-human-git",
                "response": "Question?\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: proceed?",
            },
            {"expect_resume": True, "response": "Clean reply.\nRELAY_STATUS: DONE"},
            {
                "expect_resume": True,
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
                "git_commit": "sneaky worker commit",
                "response": "Committed.\nRELAY_STATUS: DONE",
            },
            {"expect_resume": True, "response": "No-op follow-up.\nRELAY_STATUS: DONE"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))

    r1 = runner_mod.start_job(
        store, cwd=repo, brief="Fix", backend="fake", job_id="j-human-git", allow_globs=["src/**"], quiet=True
    )
    assert r1["state"] == "need_input"
    assert "files" not in store.load_job("j-human-git")["gate_baseline"]

    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Human"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "--allow-empty", "-m", "human"],
        check=True,
        capture_output=True,
    )

    r2 = runner_mod.reply_job(store, job_id="j-human-git", message="Proceed", quiet=True)
    assert r2["state"] == "awaiting_review"
    assert r2["last_round"]["gate"]["passed"] is True
    assert r2["last_round"]["gate"]["touched_files"] == []

    r3 = runner_mod.reply_job(store, job_id="j-human-git", message="Continue", quiet=True)
    assert r3["state"] == "gate_failed"
    assert any("Unauthorized git commit" in v for v in r3["last_round"]["gate"]["violations"])

    r4 = runner_mod.reply_job(store, job_id="j-human-git", message="No-op", quiet=True)
    assert r4["state"] == "gate_failed"
    assert any("Unauthorized git commit" in v for v in r4["last_round"]["gate"]["violations"])
    assert r4["last_round"]["gate"]["head_before"] == r3["last_round"]["gate"]["head_before"]


def test_revert_reports_incomplete_on_remaining_git_config_drift_until_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from relaypass.adapters.fake import FakeAdapter

    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    config_path = repo / ".git" / "config"
    original_config = config_path.read_bytes()
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"session_id": "s-config-drift", "response": "Done.\nRELAY_STATUS: DONE"}),
    )
    original_run_round = FakeAdapter.run_round

    def tamper_config(self, **kwargs):
        subprocess.run(
            ["git", "-C", str(kwargs["cwd"]), "config", "core.excludesFile", str(tmp_path / "hidden-ignore")],
            check=True,
            capture_output=True,
        )
        return original_run_round(self, **kwargs)

    monkeypatch.setattr(FakeAdapter, "run_round", tamper_config)
    started = runner_mod.start_job(
        store, cwd=repo, brief="Fix", backend="fake", job_id="j-config-drift", allow_globs=["src/**"], quiet=True
    )
    assert started["state"] == "gate_failed"
    assert started["touched_files"] == []
    assert any(".git/config" in v for v in started["last_round"]["gate"]["violations"])

    first = runner_mod.revert_job(store, job_id="j-config-drift", reason="cleanup")
    assert first["state"] == "revert_incomplete"
    assert any(".git/config" in item for item in first["revert"]["skipped"])

    subprocess.run(
        ["git", "-C", str(repo), "config", "--unset-all", "core.excludesFile"],
        check=True,
        capture_output=True,
    )
    config_path.write_bytes(original_config)
    assert config_path.read_bytes() == original_config

    second = runner_mod.revert_job(store, job_id="j-config-drift", reason="cleanup after manual restore")
    assert second["state"] == "reverted"
    assert second["revert"]["skipped"] == []


def test_accept_rejects_cancelling_job(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state")
    store.create_job({
        "job_id": "stopping-accept",
        "state": "cancelling",
        "cwd": str(repo),
        "role": "worker",
        "backend": "fake",
        "model": "fake-worker",
        "effort": "high",
    })

    with pytest.raises(RelayError) as exc:
        runner_mod.accept_job(store, job_id="stopping-accept")

    assert exc.value.code == "job_cancelling"
    assert store.load_job("stopping-accept")["state"] == "cancelling"


def test_revert_refuses_terminal_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    script = tmp_path / "term.json"
    script.write_text(
        json.dumps([{"writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"}, "response": "ok\nRELAY_STATUS: DONE"}]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    jid = runner_mod.start_job(store, cwd=repo, brief="Fix", backend="fake", allow_globs=["src/**"], quiet=True)["job_id"]
    runner_mod.accept_job(store, job_id=jid, note="accepted")
    (repo / "src" / "calc.py").write_text("# user post-accept edit\n", encoding="utf-8")

    with pytest.raises(RelayError) as exc:
        runner_mod.revert_job(store, job_id=jid, reason="stale revert")
    assert exc.value.code == "job_terminal"
    assert (repo / "src" / "calc.py").read_text(encoding="utf-8") == "# user post-accept edit\n"


def test_worktree_patch_cleared_when_reply_undoes_all_edits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    subprocess.run(["git", "-C", str(repo), "config", "core.autocrlf", "false"], check=True, capture_output=True)
    orig = "def add(a, b):\n    return a - b\n"
    (repo / "src" / "calc.py").write_bytes(orig.encode("utf-8"))
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "--allow-empty", "-qm", "normalize lf"], check=True, capture_output=True)
    store = JobStore(tmp_path / "state")
    script = tmp_path / "wt_undo.json"
    script.write_text(
        json.dumps([
            {"session_id": "s-wt", "writes": {"src/calc.py": "STALE = True\n"}, "response": "r1\nRELAY_STATUS: DONE"},
            {"expect_resume": True, "writes": {"src/calc.py": orig}, "response": "r2\nRELAY_STATUS: DONE"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    r1 = runner_mod.start_job(
        store, cwd=repo, brief="Edit", backend="fake", job_id="j-wt-undo",
        allow_globs=["src/**"], use_worktree=True, quiet=True,
    )
    p1 = Path(r1["patch_path"])
    assert p1.is_file() and "STALE" in p1.read_text(encoding="utf-8")

    r2 = runner_mod.reply_job(store, job_id="j-wt-undo", message="undo all", quiet=True)
    assert r2["touched_files"] == []
    assert r2["patch_path"] is None
    assert not p1.exists()
    runner_mod.cancel_job(store, job_id="j-wt-undo")


def test_start_persists_profile_review_false_for_cycle_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo)
    cfg = tmp_path / "cfg.toml"
    cfg.write_text(
        '[defaults]\n'
        'backend = "fake"\n'
        'review = false\n'
        'max_fix_rounds = 0\n'
        'enforce_verify = true\n'
        'reviewer_backend = "fake"\n'
        'reviewer_model = "m-rev"\n'
        'reviewer_effort = "high"\n',
        encoding="utf-8",
    )
    script = tmp_path / "s_cfg.json"
    script.write_text(
        json.dumps([
            {"session_id": "s-cfg", "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"}, "response": "q\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: ok?"},
            {"expect_role": "worker", "expect_resume": True, "response": "done\nRELAY_STATUS: DONE"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    review_calls: list[dict] = []
    monkeypatch.setattr(runner_mod, "review_job", lambda *a, **kw: review_calls.append(kw))

    rc1, o1 = _run_cli(
        ["start", "--state-dir", str(state), "--config", str(cfg), "-q", "--cwd", str(repo),
         "--allow", "src/**", "--brief", "Fix", "--job-id", "j-cfg"],
        capsys,
    )
    assert rc1 == 2 and o1["state"] == "need_input"
    stored = JobStore(state).load_job("j-cfg")
    assert stored["review"] is False
    assert stored["max_fix_rounds"] == 0
    assert stored["enforce_verify"] is True
    assert stored["reviewer_backend"] == "fake"
    assert stored["reviewer_model"] == "m-rev"
    assert stored["reviewer_effort"] == "high"

    rc2, o2 = _run_cli(
        ["cycle", "--state-dir", str(state), "--config", str(cfg), "-q", "--resume-job", "j-cfg", "--message", "yes"],
        capsys,
    )
    assert rc2 == 0
    assert o2["state"] == "completed"
    assert review_calls == []


def test_reviewer_gate_failure_records_edits_for_reply_and_revert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    script = tmp_path / "reviewer_edit.json"
    script.write_text(
        json.dumps([
            {
                "session_id": "sess-reviewer-edit",
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
                "response": "Done.\nRELAY_STATUS: DONE",
            },
            {
                "expect_role": "reviewer",
                "writes": {"rogue.txt": "reviewer wrote this\n"},
                "response": "Looks good.\nREVIEW_VERDICT: PASS",
            },
            {
                "expect_role": "worker",
                "expect_resume": True,
                "response": "No further edits.\nRELAY_STATUS: DONE",
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))

    started = runner_mod.start_job(
        store,
        cwd=repo,
        brief="Fix",
        backend="fake",
        job_id="j-review-edit",
        allow_globs=["src/**"],
        quiet=True,
    )
    assert started["state"] == "awaiting_review"
    reviewed = runner_mod.review_job(store, job_id="j-review-edit", quiet=True)
    assert reviewed["state"] == "gate_failed"
    assert reviewed["touched_files"] == ["rogue.txt", "src/calc.py"]

    replied = runner_mod.reply_job(store, job_id="j-review-edit", message="continue", quiet=True)
    assert replied["state"] == "gate_failed"
    assert "rogue.txt" in replied["touched_files"]
    assert any("rogue.txt" in violation for violation in replied["last_round"]["gate"]["violations"])

    reverted = runner_mod.revert_job(store, job_id="j-review-edit", reason="cleanup")
    assert reverted["state"] == "reverted"
    assert not (repo / "rogue.txt").exists()
    assert (repo / "src" / "calc.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"


def test_review_inherits_stored_reviewer_settings_and_same_backend_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from relaypass.adapters.fake import FakeAdapter

    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    script = tmp_path / "stored_review.json"
    script.write_text(
        json.dumps([
            {"response": "Done.\nRELAY_STATUS: DONE"},
            {"expect_role": "reviewer", "response": "Clean.\nREVIEW_VERDICT: PASS"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    calls: list[dict] = []
    original_run_round = FakeAdapter.run_round

    def spy_run_round(self, **kwargs):
        calls.append(kwargs)
        return original_run_round(self, **kwargs)

    monkeypatch.setattr(FakeAdapter, "run_round", spy_run_round)
    runner_mod.start_job(
        store,
        cwd=repo,
        brief="Fix",
        backend="fake",
        job_id="j-stored-review",
        binary="stored-fake-binary",
        reviewer_backend="fake",
        reviewer_model="stored-model",
        reviewer_effort="low",
        quiet=True,
    )
    result = runner_mod.review_job(store, job_id="j-stored-review", quiet=True)

    assert result["last_review"]["backend"] == "fake"
    assert result["last_review"]["model"] == "stored-model"
    assert result["last_review"]["effort"] == "low"
    assert calls[-1]["binary"] == "stored-fake-binary"


@pytest.mark.parametrize("explicit_model", [None, "cli-override"])
def test_cli_cycle_resume_preserves_stored_reviewer_config_unless_overridden(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    explicit_model: str | None,
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    store = JobStore(state)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[defaults]\n'
        'backend = "fake"\n'
        'reviewer_backend = "fake"\n'
        'reviewer_model = "global-model"\n'
        'reviewer_effort = "high"\n',
        encoding="utf-8",
    )
    job_id = "j-cli-stored" if explicit_model is None else "j-cli-override"
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({
            "session_id": f"sess-{job_id}",
            "response": "Proceed?\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: proceed?",
        }),
    )
    paused = runner_mod.start_job(
        store,
        cwd=repo,
        brief="Fix",
        backend="fake",
        job_id=job_id,
        reviewer_backend="fake",
        reviewer_model="stored-model",
        reviewer_effort="low",
        quiet=True,
    )
    assert paused["state"] == "need_input"

    resume_script = tmp_path / f"{job_id}.json"
    resume_script.write_text(
        json.dumps([
            {"expect_role": "worker", "expect_resume": True, "response": "Done.\nRELAY_STATUS: DONE"},
            {"expect_role": "reviewer", "response": "Clean.\nREVIEW_VERDICT: PASS"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(resume_script))
    argv = [
        "cycle", "--state-dir", str(state), "--config", str(cfg), "-q",
        "--resume-job", job_id, "--message", "Proceed",
    ]
    if explicit_model is not None:
        argv += ["--reviewer-model", explicit_model]
    rc, result = _run_cli(argv, capsys)

    assert rc == 0
    assert result["state"] == "ready_for_final_review"
    assert result["last_review"]["model"] == (explicit_model or "stored-model")
    assert result["last_review"]["effort"] == "low"
    stored = store.load_job(job_id)
    assert stored["reviewer_backend"] == "fake"
    assert stored["reviewer_model"] == (explicit_model or "stored-model")
    assert stored["reviewer_effort"] == "low"


def test_resume_cycle_metadata_save_reloads_concurrent_terminal_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"session_id": "sess-cycle-race", "response": "Done.\nRELAY_STATUS: DONE"}),
    )
    runner_mod.start_job(store, cwd=repo, brief="Fix", backend="fake", job_id="j-cycle-race", quiet=True)

    def reply_then_cancel(*args, **kwargs):
        runner_mod.cancel_job(store, job_id="j-cycle-race", reason="concurrent cancel")
        return {"job_id": "j-cycle-race", "state": "awaiting_review"}

    monkeypatch.setattr(runner_mod, "reply_job", reply_then_cancel)
    with pytest.raises(RelayError) as exc:
        runner_mod.run_cycle(store, resume_job_id="j-cycle-race", reply_message="continue", quiet=True)

    assert exc.value.code == "job_terminal"
    assert store.load_job("j-cycle-race")["state"] == "cancelled"
    assert store.get_active_slot("j-cycle-race") is None


def test_recompute_credits_excludes_boolean_values():
    summary = runner_mod._recompute_credits([
        {"backend": "fake", "model": "m", "credits": True, "cost_usd": False},
        {"backend": "fake", "model": "m", "credits": 1.5, "cost_usd": 0.25},
    ])

    assert summary["total_credits"] == 1.5
    assert summary["total_cost_usd"] == 0.25
    assert summary["by_model"]["fake/m"]["credits"] == 1.5


def test_review_job_does_not_inherit_model_across_explicit_backend_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"session_id": "sess-x", "response": "Done.\nRELAY_STATUS: DONE"}),
    )
    runner_mod.start_job(
        store,
        cwd=repo,
        brief="Fix",
        backend="fake",
        job_id="j-switch",
        reviewer_backend="codex",
        reviewer_model="codex-only-model",
        reviewer_effort="xhigh",
        quiet=True,
    )
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"expect_role": "reviewer", "response": "OK.\nREVIEW_VERDICT: PASS"}),
    )
    out = runner_mod.review_job(store, job_id="j-switch", reviewer_backend="fake", quiet=True)
    assert out["last_review"]["backend"] == "fake"
    assert out["last_review"]["model"] == "fake-reviewer"
    assert out["last_review"]["effort"] == "high"


@pytest.mark.skipif(os.name != "nt", reason="Windows .cmd launcher test")
def test_windows_cmd_launcher_ignores_cwd_stdlib_shadow(tmp_path: Path):
    from relaypass import __version__

    (tmp_path / "secrets.py").write_text('raise RuntimeError("shadowed stdlib secrets")\n', encoding="utf-8")
    (tmp_path / "json.py").write_text('raise RuntimeError("shadowed stdlib json")\n', encoding="utf-8")
    launcher = Path(__file__).resolve().parents[1] / "bin" / "relaypass.cmd"
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    r = subprocess.run(
        ["cmd.exe", "/c", str(launcher), "--version"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, r.stderr
    assert __version__ in r.stdout


def test_allow_commit_worktree_tracks_reviews_and_exports_committed_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    committed = "def add(a, b):\n    return a + b  # committed worker change\n"
    script = tmp_path / "allow_commit_worktree.json"
    script.write_text(
        json.dumps([
            {
                "session_id": "sess-commit-wt",
                "response": "Question?\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: proceed?",
            },
            {
                "expect_role": "worker",
                "expect_resume": True,
                "writes": {"src/calc.py": committed},
                "git_commit": "allowed worker commit",
                "response": "Committed.\nRELAY_STATUS: DONE",
            },
            {
                "expect_role": "reviewer",
                "expect_resume": False,
                "expect_prompt_contains": ["src/calc.py", "+    return a + b  # committed worker change"],
                "response": "Clean.\nREVIEW_VERDICT: PASS",
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    started = runner_mod.start_job(
        store,
        cwd=repo,
        brief="Fix add",
        backend="fake",
        job_id="j-commit-wt",
        allow_globs=["src/calc.py"],
        forbid_commit=False,
        use_worktree=True,
        quiet=True,
    )
    assert started["state"] == "need_input"

    replied = runner_mod.reply_job(store, job_id="j-commit-wt", message="Proceed", quiet=True)
    assert replied["state"] == "awaiting_review"
    assert replied["touched_files"] == ["src/calc.py"]
    patch = Path(replied["patch_path"])
    assert patch.is_file()
    assert "+    return a + b  # committed worker change" in patch.read_text(encoding="utf-8")

    reviewed = runner_mod.review_job(store, job_id="j-commit-wt", quiet=True)
    assert reviewed["state"] == "ready_for_final_review"
    worktree = Path(reviewed["worktree_path"])
    assert worktree.is_dir()
    runner_mod.accept_job(store, job_id="j-commit-wt")
    assert not worktree.exists()
    assert patch.is_file()

    denied_script = tmp_path / "denied_commit.json"
    denied_script.write_text(
        json.dumps({
            "writes": {"src/calc.py": committed},
            "git_commit": "denied worker commit",
            "response": "Committed.\nRELAY_STATUS: DONE",
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(denied_script))
    denied = runner_mod.start_job(
        store,
        cwd=repo,
        brief="Fix add",
        backend="fake",
        job_id="j-commit-denied",
        deny_globs=["src/calc.py"],
        forbid_commit=False,
        use_worktree=True,
        quiet=True,
    )
    assert denied["state"] == "gate_failed"
    assert denied["touched_files"] == ["src/calc.py"]
    assert any("forbidden path: src/calc.py" in item for item in denied["last_round"]["gate"]["violations"])
    runner_mod.cancel_job(store, job_id="j-commit-denied")


def test_review_rejects_worker_error_but_allows_reviewer_error_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"raise_error": ["adapter_crashed", "worker crashed"]}),
    )
    with pytest.raises(RelayError):
        runner_mod.start_job(store, cwd=repo, brief="Fix", backend="fake", job_id="j-worker-error", quiet=True)
    with pytest.raises(RelayError) as exc:
        runner_mod.review_job(store, job_id="j-worker-error", quiet=True)
    assert exc.value.code == "job_worker_error_ungated"
    assert store.load_job("j-worker-error")["last_error_phase"] == "worker"

    script = tmp_path / "reviewer_retry.json"
    script.write_text(
        json.dumps([
            {"session_id": "sess-reviewer-retry", "response": "Done.\nRELAY_STATUS: DONE"},
            {"expect_role": "reviewer", "raise_error": ["adapter_crashed", "reviewer crashed"]},
            {"expect_role": "reviewer", "response": "Clean.\nREVIEW_VERDICT: PASS"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    runner_mod.start_job(store, cwd=repo, brief="Fix", backend="fake", job_id="j-reviewer-error", quiet=True)
    with pytest.raises(RelayError):
        runner_mod.review_job(store, job_id="j-reviewer-error", quiet=True)
    assert store.load_job("j-reviewer-error")["last_error_phase"] == "reviewer"

    retried = runner_mod.review_job(store, job_id="j-reviewer-error", quiet=True)
    assert retried["state"] == "ready_for_final_review"


def test_reply_uses_native_session_reloaded_under_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from relaypass.adapters.fake import FakeAdapter

    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"session_id": "stale-session", "response": "Done.\nRELAY_STATUS: DONE"}),
    )
    runner_mod.start_job(store, cwd=repo, brief="Fix", backend="fake", job_id="j-reload-sid", quiet=True)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"expect_resume": True, "response": "Continued.\nRELAY_STATUS: DONE"}),
    )
    seen: dict[str, str | None] = {}
    original_run_round = FakeAdapter.run_round

    def spy_run_round(self, **kwargs):
        seen["sid"] = kwargs["resume_session_id"]
        return original_run_round(self, **kwargs)

    original_acquire = store.acquire_slot

    def update_before_acquire(job_id, **kwargs):
        job = store.load_job(job_id)
        job["native_session_id"] = "fresh-session"
        store.save_job(job)
        return original_acquire(job_id, **kwargs)

    monkeypatch.setattr(FakeAdapter, "run_round", spy_run_round)
    monkeypatch.setattr(store, "acquire_slot", update_before_acquire)
    result = runner_mod.reply_job(store, job_id="j-reload-sid", message="continue", quiet=True)

    assert seen["sid"] == "fresh-session"
    assert result["native_session_id"] == "fresh-session"


def test_reviewer_gate_recompute_preserves_committed_worker_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    committed = "def add(a, b):\n    return a + b  # committed worker change\n"
    script = tmp_path / "review_recompute_commit.json"
    script.write_text(
        json.dumps([
            {
                "session_id": "sess-review-recompute",
                "writes": {"src/calc.py": committed},
                "git_commit": "allowed worker commit",
                "response": "Committed.\nRELAY_STATUS: DONE",
            },
            {
                "expect_role": "reviewer",
                "writes": {"rogue.txt": "reviewer write\n"},
                "response": "Invalid review.\nREVIEW_VERDICT: PASS",
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    runner_mod.start_job(
        store,
        cwd=repo,
        brief="Fix add",
        backend="fake",
        job_id="j-review-recompute",
        allow_globs=["src/calc.py"],
        forbid_commit=False,
        use_worktree=True,
        quiet=True,
    )

    reviewed = runner_mod.review_job(store, job_id="j-review-recompute", quiet=True)
    assert reviewed["state"] == "gate_failed"
    assert reviewed["touched_files"] == ["rogue.txt", "src/calc.py"]
    patch = Path(reviewed["patch_path"])
    assert "+    return a + b  # committed worker change" in patch.read_text(encoding="utf-8")
    runner_mod.cancel_job(store, job_id="j-review-recompute")


def test_worktree_revert_reports_shared_git_config_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from relaypass.adapters.fake import FakeAdapter

    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"session_id": "sess-wt-config", "response": "Done.\nRELAY_STATUS: DONE"}),
    )
    original_run_round = FakeAdapter.run_round

    def tamper_shared_config(self, **kwargs):
        subprocess.run(
            ["git", "-C", str(kwargs["cwd"]), "config", "core.excludesFile", str(tmp_path / "hidden-ignore")],
            check=True,
            capture_output=True,
        )
        return original_run_round(self, **kwargs)

    monkeypatch.setattr(FakeAdapter, "run_round", tamper_shared_config)
    started = runner_mod.start_job(
        store, cwd=repo, brief="Fix", backend="fake", job_id="j-wt-config", use_worktree=True, quiet=True
    )
    assert started["state"] == "gate_failed"

    reverted = runner_mod.revert_job(store, job_id="j-wt-config", reason="cleanup")
    assert reverted["state"] == "revert_incomplete"
    assert any(".git/config" in item for item in reverted["revert"]["skipped"])


def test_worktree_revert_ignores_source_local_index_audit_and_worktree_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    subprocess.run(
        ["git", "-C", str(repo), "update-index", "--assume-unchanged", "src/calc.py"],
        check=True,
        capture_output=True,
    )
    (repo / "runs" / "test_access.log").write_text("source-local audit state\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "config", "extensions.worktreeConfig", "true"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "--worktree", "relaypass.sourceOnly", "true"],
        check=True,
        capture_output=True,
    )
    store = JobStore(tmp_path / "state")
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"session_id": "sess-wt-local", "raise_error": ["adapter_crashed", "stop round"]}),
    )
    with pytest.raises(RelayError):
        runner_mod.start_job(
            store,
            cwd=repo,
            brief="Fix",
            backend="fake",
            job_id="j-wt-local",
            audit_logs=["runs/test_access.log"],
            use_worktree=True,
            quiet=True,
        )

    reverted = runner_mod.revert_job(store, job_id="j-wt-local", reason="cleanup")
    assert reverted["state"] == "reverted"
    assert reverted["revert"]["skipped"] == []
