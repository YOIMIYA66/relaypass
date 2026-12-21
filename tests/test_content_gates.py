"""Regression tests for mechanical content gates and structural compatibility."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import relaypass.policy_content as policy_content_mod
import relaypass.runner_cycle as cycle_mod
import relaypass.runner_worker as worker_mod
from relaypass.core import RelayError
from relaypass.policy import (
    VerifyResult,
    capture_snapshot,
    evaluate_gate,
    export_worktree_patch,
    format_verify_failure,
    git_diff_excerpt,
    run_verify_commands,
)
from relaypass.policy_content import (
    count_diff_lines,
    evaluate_content_gates,
    scan_added_secrets,
    validate_content_gate_args,
)
from relaypass.runner_cycle import review_job, run_cycle
from relaypass.runner_worker import reply_job, start_job
from relaypass.store import JobStore

_DONE = "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: complete\n"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "core.autocrlf", "false")
    _write(repo / "tracked.txt", "one\ntwo\nthree\n")
    _write(repo / "deleted-secret.txt", "clean\n")
    _write(repo / "binary.dat", "original\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD").stdout.decode().strip()


def _fake_script(tmp_path: Path, steps: list[dict]) -> Path:
    path = tmp_path / "fake-script.json"
    _write(path, json.dumps(steps) + "\n")
    return path


def test_max_files_changed_exact_limit_and_invalid_values(tmp_path: Path):
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    _write(repo / "one.txt", "one\n")
    _write(repo / "two.txt", "two\n")

    assert evaluate_content_gates(repo, ["one.txt"], base_head=base, max_files_changed=1) == []
    violations = evaluate_content_gates(repo, ["one.txt", "two.txt"], base_head=base, max_files_changed=1)
    assert violations == ["Touched file count 2 exceeds --max-files-changed 1"]

    for value in (0, -1, True, 1.5, "1"):
        with pytest.raises(RelayError) as exc:
            validate_content_gate_args(max_files_changed=value)
        assert exc.value.code == "invalid_args"
        with pytest.raises(RelayError):
            validate_content_gate_args(max_diff_lines=value)


def test_max_diff_lines_combines_tracked_and_untracked_and_skips_binary(tmp_path: Path):
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    _write(repo / "tracked.txt", "one\nchanged\nthree\nfour\n")
    _write(repo / "new.txt", "new one\nnew two\n")
    (repo / "new-binary.dat").write_bytes(b"abc\x00def\nmore\n")
    (repo / "binary.dat").write_bytes(bytes(range(256)) * 8)
    touched = ["tracked.txt", "new.txt", "new-binary.dat", "binary.dat"]

    assert count_diff_lines(repo, touched, base_head=base) == 5
    assert evaluate_content_gates(repo, touched, base_head=base, max_diff_lines=5) == []
    assert evaluate_content_gates(repo, touched, base_head=base, max_diff_lines=4) == [
        "Changed diff lines 5 exceeds --max-diff-lines 4"
    ]
    (repo / "tracked.txt").unlink()
    assert count_diff_lines(repo, ["tracked.txt", "missing.txt"], base_head=base) == 3


def test_count_diff_lines_non_git_fallback_handles_non_utf8(tmp_path: Path):
    _write(tmp_path / "plain.txt", "one\ntwo\n")
    (tmp_path / "non-utf8.txt").write_bytes(b"one\xff\ntwo\n")
    (tmp_path / "binary.bin").write_bytes(b"one\x00two\n")

    assert count_diff_lines(tmp_path, ["plain.txt", "non-utf8.txt", "binary.bin", "missing.txt"]) == 4


def _secret_values() -> dict[str, str]:
    return {
        "private_key": "-----BEGIN " + "PRIVATE KEY-----",
        "aws_access_key": "AKIA" + "A1B2C3D4E5F6G7H8",
        "github_token": "ghp_" + "a" * 36,
        "slack_token": "xoxb-" + "abc123XYZab",
        "anthropic_key": "sk-ant-" + "A1_" * 7,
        "openai_key": "sk-proj-" + "Z9_" * 11,
        "google_api_key": "AIza" + "a" * 35,
    }


@pytest.mark.parametrize("rule", list(_secret_values()))
def test_block_secrets_detects_each_rule_without_leaking_value(tmp_path: Path, rule: str):
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    secret = _secret_values()[rule]
    _write(repo / "tracked.txt", f"clean = True\ncredential = '{secret}'\n")

    findings = scan_added_secrets(repo, ["tracked.txt"], base_head=base)
    assert any(finding["rule"] == rule for finding in findings)
    assert all(set(finding) == {"rule", "path", "line"} for finding in findings)
    assert all(finding["path"] == "tracked.txt" and finding["line"] == 2 for finding in findings)
    assert all(secret not in str(finding) for finding in findings)
    violations = evaluate_content_gates(repo, ["tracked.txt"], base_head=base, block_secrets=True)
    assert any(f"({rule})" in violation and "tracked.txt:2" in violation for violation in violations)
    assert secret not in "\n".join(violations)


def test_deleted_secret_lines_and_clean_code_do_not_trigger(tmp_path: Path):
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    secret = _secret_values()["aws_access_key"]
    _write(repo / "deleted-secret.txt", f"credential = '{secret}'\n")
    _git(repo, "add", "deleted-secret.txt")
    _git(repo, "commit", "-m", "add credential")
    committed = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    _write(repo / "deleted-secret.txt", "clean = True\n")
    _write(repo / "clean.py", "from sklearn import metrics\nshort = 'AKIA123'\n")

    assert scan_added_secrets(repo, ["deleted-secret.txt"], base_head=committed) == []
    assert evaluate_content_gates(repo, ["deleted-secret.txt"], base_head=committed, block_secrets=True) == []
    assert evaluate_content_gates(repo, ["clean.py"], base_head=base, block_secrets=True) == []


def test_untracked_secret_line_numbers_binary_and_large_files(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    secret = _secret_values()["slack_token"]
    _write(repo / "new.txt", f"clean\n{secret}\n")
    (repo / "binary.bin").write_bytes(secret.encode() + b"\x00" + secret.encode())
    _write(repo / "large.txt", "x" * (512 * 1024 + 1) + "\n" + secret)

    findings = scan_added_secrets(repo, ["new.txt", "binary.bin", "large.txt"])
    assert findings == [{"rule": "slack_token", "path": "new.txt", "line": 2}]


def test_secret_violations_are_capped(tmp_path: Path):
    secret = _secret_values()["google_api_key"]
    _write(tmp_path / "many.txt", "".join(f"key_{index} = {secret}\n" for index in range(12)))

    violations = evaluate_content_gates(tmp_path, ["many.txt"], block_secrets=True)
    assert len(violations) == 11
    assert violations[-1] == "(+2 more)"
    assert secret not in "\n".join(violations)


def test_added_body_lines_starting_with_plus_plus_are_not_headers(tmp_path: Path):
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    secret = _secret_values()["aws_access_key"]
    _write(repo / "tracked.txt", f"++ not a header\n++ /dev/null\nvalue = '{secret}'\n")

    findings = scan_added_secrets(repo, ["tracked.txt"], base_head=base)

    assert findings == [{"rule": "aws_access_key", "path": "tracked.txt", "line": 3}]


def test_quoted_non_ascii_diff_paths_are_decoded(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    name = "caf\u00e9-\u00e9.txt"
    _write(repo / name, "clean\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add non-ascii")
    base = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    _write(repo / name, f"clean\n{_secret_values()['github_token']}\n")

    assert scan_added_secrets(repo, [name], base_head=base) == [
        {"rule": "github_token", "path": name, "line": 2}
    ]


def test_evaluate_gate_integrates_content_gates_for_writable_roles(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    before = __import__("relaypass.policy", fromlist=["capture_snapshot"]).capture_snapshot(repo)
    _write(repo / "one.txt", "one\n")
    _write(repo / "two.txt", "two\n")
    after = __import__("relaypass.policy", fromlist=["capture_snapshot"]).capture_snapshot(repo)

    gate = evaluate_gate(before, after, role="worker", cwd=repo, max_files_changed=1)
    assert not gate.passed
    assert "Touched file count 2 exceeds --max-files-changed 1" in gate.violations
    readonly = evaluate_gate(before, after, role="readonly", cwd=repo, max_files_changed=1)
    assert not any("max-files-changed" in violation for violation in readonly.violations)


def test_start_job_content_gate_failure_is_persisted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(_fake_script(tmp_path, [{
        "session_id": "start-gate", "writes": {"new.txt": "one\ntwo\n"}, "response": _DONE,
    }])))
    store = JobStore(tmp_path / "state")

    result = start_job(
        store, cwd=repo, brief="write", backend="fake", job_id="start-gate", quiet=True, max_diff_lines=1
    )
    job = store.load_job("start-gate")
    assert result["state"] == job["state"] == "gate_failed"
    assert job["max_diff_lines"] == 1
    assert "Changed diff lines 2 exceeds --max-diff-lines 1" in job["rounds"][-1]["gate"]["violations"]


def test_reply_job_inherits_all_persisted_content_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    secret = _secret_values()["github_token"]
    script = _fake_script(tmp_path, [
        {"session_id": "reply-gate", "writes": {"one.txt": "one\n"}, "response": _DONE},
        {"expect_resume": True, "writes": {"two.txt": f"one\ntwo\n{secret}\n"}, "response": _DONE},
    ])
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    store = JobStore(tmp_path / "state")
    started = start_job(
        store, cwd=repo, brief="write", backend="fake", job_id="reply-gate", quiet=True,
        max_files_changed=1, max_diff_lines=2, block_secrets=True,
    )
    assert started["state"] == "awaiting_review"

    replied = reply_job(store, job_id="reply-gate", message="continue", quiet=True)
    job = store.load_job("reply-gate")
    violations = job["rounds"][-1]["gate"]["violations"]
    assert replied["state"] == "gate_failed"
    assert (job["max_files_changed"], job["max_diff_lines"], job["block_secrets"]) == (1, 2, True)
    assert "Touched file count 2 exceeds --max-files-changed 1" in violations
    assert "Changed diff lines 4 exceeds --max-diff-lines 2" in violations
    assert any("github_token" in violation for violation in violations)
    assert secret not in "\n".join(violations)


def test_reply_diff_line_budget_covers_earlier_committed_rounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(_fake_script(tmp_path, [
        {"session_id": "commit-gate", "writes": {"one.txt": "one\ntwo\n"}, "response": _DONE},
        {"expect_resume": True, "writes": {"two.txt": "one\ntwo\n"}, "response": _DONE},
    ])))
    store = JobStore(tmp_path / "state")
    started = start_job(
        store, cwd=repo, brief="write", backend="fake", job_id="commit-gate", quiet=True,
        forbid_commit=False, max_diff_lines=3,
    )
    assert started["state"] == "awaiting_review"
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "round one")

    replied = reply_job(store, job_id="commit-gate", message="continue", quiet=True)

    assert replied["state"] == "gate_failed"
    assert "Changed diff lines 4 exceeds --max-diff-lines 3" in store.load_job("commit-gate")["rounds"][-1]["gate"]["violations"]


def test_review_job_works_standalone_in_fresh_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(_fake_script(tmp_path, [
        {"session_id": "fresh-review", "writes": {"one.txt": "one\n"}, "response": _DONE},
        {"response": _DONE},
    ])))
    store = JobStore(tmp_path / "state")
    assert start_job(
        store, cwd=repo, brief="write", backend="fake", job_id="fresh-review", quiet=True
    )["state"] == "awaiting_review"
    root = Path(__file__).resolve().parents[1]
    code = (
        "import sys\nfrom pathlib import Path\n"
        "from relaypass.runner_cycle import review_job\nfrom relaypass.store import JobStore\n"
        "print(review_job(JobStore(Path(sys.argv[1])), job_id=sys.argv[2], quiet=True)['state'])\n"
    )

    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", code, str(tmp_path / "state"), "fresh-review"],
        cwd=root, capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONPATH": str(root)}, timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert store.load_job("fresh-review")["last_review"]["gate_passed"] is True


def test_run_cycle_passes_content_gates_to_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(_fake_script(tmp_path, [{
        "writes": {"one.txt": "one\n", "two.txt": "two\n"}, "response": _DONE,
    }])))
    store = JobStore(tmp_path / "state")

    result = run_cycle(
        store, cwd=repo, brief="write", backend="fake", job_id="cycle-gate", review=False,
        quiet=True, max_files_changed=1,
    )
    job = store.load_job("cycle-gate")
    assert result["state"] == "gate_failed"
    assert job["max_files_changed"] == 1
    assert "Touched file count 2 exceeds --max-files-changed 1" in job["rounds"][-1]["gate"]["violations"]


def test_runner_run_cycle_forwards_content_gates_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from relaypass.runner import run_cycle as public_run_cycle

    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(_fake_script(tmp_path, [{
        "writes": {"one.txt": "one\n", "two.txt": "two\n"}, "response": _DONE,
    }])))
    store = JobStore(tmp_path / "state")

    result = public_run_cycle(
        store, cwd=repo, brief="write", backend="fake", job_id="cycle-forwarded",
        review=False, quiet=True, max_files_changed=1,
    )

    assert result["state"] == "gate_failed"


def test_start_job_validates_before_adapter_or_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(worker_mod, "get_adapter", lambda name: pytest.fail("adapter must not be resolved"))
    store = JobStore(tmp_path / "state")

    with pytest.raises(RelayError) as exc:
        start_job(
            store, cwd=tmp_path, brief="write", backend="fake", use_worktree=True,
            max_files_changed=0, quiet=True,
        )
    assert exc.value.code == "invalid_args"
    assert not (tmp_path / "state" / "worktrees").exists()


def test_structural_reexports_and_limits():
    assert all(callable(symbol) for symbol in (
        run_verify_commands, format_verify_failure, git_diff_excerpt, export_worktree_patch, review_job, run_cycle,
    ))
    assert VerifyResult.__module__ == "relaypass.policy_verify"
    assert cycle_mod._run_review_round.__module__ == "relaypass.runner_cycle_review"
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(root / "scripts" / "check_limits.py")],
        cwd=root, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    for relative in ("relaypass/policy.py", "relaypass/runner_cycle.py"):
        lines = (root / relative).read_text(encoding="utf-8").splitlines()
        effective = sum(bool(line.strip()) and not line.lstrip().startswith("#") for line in lines)
        assert effective <= 450, (relative, effective)


def test_unborn_repo_staged_file_is_counted_and_secret_scanned(tmp_path: Path):
    repo = tmp_path / "unborn"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "core.autocrlf", "false")
    secret = _secret_values()["github_token"]
    _write(repo / "staged.txt", f"one\ntwo\ncredential = '{secret}'\n")
    _git(repo, "add", "staged.txt")

    assert count_diff_lines(repo, ["staged.txt"]) == 3
    assert scan_added_secrets(repo, ["staged.txt"]) == [
        {"rule": "github_token", "path": "staged.txt", "line": 3}
    ]
    violations = evaluate_content_gates(repo, ["staged.txt"], max_diff_lines=2, block_secrets=True)
    assert any("Changed diff lines 3 exceeds --max-diff-lines 2" in v for v in violations)
    assert any("github_token" in v and "staged.txt:3" in v for v in violations)


def test_unsaved_git_baseline_probe_failure_is_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    real_git = policy_content_mod._git

    def fake_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        if args[:3] == ("rev-parse", "--verify", "HEAD"):
            return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: unexpected baseline failure")
        return real_git(cwd, *args)

    monkeypatch.setattr(policy_content_mod, "_git", fake_git)
    with pytest.raises(RelayError) as exc:
        count_diff_lines(repo, ["tracked.txt"])
    assert exc.value.code == "git_diff_failed"
    with pytest.raises(RelayError):
        scan_added_secrets(repo, ["tracked.txt"])


def test_oversized_and_unreadable_files_are_reported_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo / "clean.txt", "clean = True\n")
    (repo / "binary.bin").write_bytes(b"abc\x00def\n")
    _write(repo / "large.txt", "x" * (512 * 1024 + 1))
    _write(repo / "unreadable.txt", "clean = True\n")
    real_open = Path.open

    def deny_unreadable(self: Path, *args, **kwargs):
        if self.name == "unreadable.txt":
            raise PermissionError("denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_unreadable)
    paths = ["clean.txt", "binary.bin", "large.txt", "unreadable.txt"]
    unscanned: list[dict[str, str]] = []
    assert scan_added_secrets(repo, paths, unscanned_files=unscanned) == []
    assert unscanned == [
        {"path": "large.txt", "reason": "oversized"},
        {"path": "unreadable.txt", "reason": "unreadable"},
    ]
    details: dict[str, object] = {}
    violations = evaluate_content_gates(repo, paths, block_secrets=True, details=details)
    assert details["unscanned_files"] == unscanned
    assert any("unscanned_files" in v and "large.txt" in v and "oversized" in v for v in violations)
    assert any("unscanned_files" in v and "unreadable.txt" in v and "unreadable" in v for v in violations)
    assert not any("clean.txt" in v or "binary.bin" in v for v in violations)
    assert evaluate_content_gates(repo, ["clean.txt", "binary.bin"], block_secrets=True) == []


def test_evaluate_gate_surfaces_unscanned_files_and_fails_closed(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo / "large.txt", "x" * (512 * 1024 + 1))
    before = capture_snapshot(repo)
    after = capture_snapshot(repo)

    gate = evaluate_gate(
        before, after, role="worker", touched_override=["large.txt"], cwd=repo, block_secrets=True
    )
    assert not gate.passed
    assert gate.unscanned_files == [{"path": "large.txt", "reason": "oversized"}]
    assert gate.to_dict()["unscanned_files"] == gate.unscanned_files
    assert any("unscanned_files" in v and "large.txt" in v for v in gate.violations)
    assert "unscanned_files" not in evaluate_gate(before, after, role="worker", cwd=repo).to_dict()
