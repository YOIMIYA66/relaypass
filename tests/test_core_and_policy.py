"""Tests for response trailer parsing, glob policy matching, and git mechanical gates."""

from __future__ import annotations

import subprocess
from pathlib import Path

from agent_relay.core import parse_turn_response
from agent_relay.policy import (
    capture_snapshot,
    compute_delta,
    evaluate_gate,
    git_diff_excerpt,
    globs_may_overlap,
    matches_any,
    run_verify_commands,
)


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "src" / "secret.py").write_text("k = 'a'\n", encoding="utf-8")
    (repo / "runs").mkdir(exist_ok=True)
    (repo / "runs" / "test_access.log").write_text("sealed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


def test_parse_turn_response_worker_and_reviewer():
    p1 = parse_turn_response(
        "Did work.\n**RELAY_STATUS**: NEED_INPUT\nRELAY_QUESTION: Use A or B?\nRELAY_SUMMARY: paused",
        role="worker",
    )
    assert p1.status == "NEED_INPUT"
    assert p1.question == "Use A or B?"
    assert p1.summary == "paused"
    assert p1.inferred is False

    p2 = parse_turn_response("Stop.\n- RELAY_STATUS：BLOCKED\nRELAY_REASON: touches frozen test set", role="worker")
    assert p2.status == "BLOCKED"
    assert p2.reason == "touches frozen test set"

    r_pass = parse_turn_response("All checks green.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean", role="reviewer")
    assert r_pass.status == "PASS"
    assert r_pass.inferred is False

    # Fail-closed when reviewer omits explicit REVIEW_VERDICT
    r_missing = parse_turn_response("Looks mostly okay to me.", role="reviewer")
    assert r_missing.status == "FAIL"
    assert r_missing.inferred is True
    assert r_missing.reason == "missing_review_verdict_trailer"


def test_matches_any_and_globs_overlap():
    assert matches_any("tests/test_a.py", ["tests/**/*.py"])
    assert matches_any("tests\\sub\\test_b.py", ["tests/**/*.py"])
    assert matches_any("data/test/sealed.jsonl", ["data/test/**"])
    assert matches_any("docs/readme.md", ["docs/"])
    assert not matches_any("scripts/run.py", ["tests/**/*.py"])

    assert not globs_may_overlap(["src/a.py"], ["tests/test_a.py"])
    assert not globs_may_overlap(["src/**"], ["tests/**"])
    assert not globs_may_overlap(["src/foo/"], ["src/bar/"])
    assert globs_may_overlap(["src/foo/"], ["src/foo/bar.py"])
    assert globs_may_overlap(["src/foo/"], ["src/foo/sub/bar.py"])
    assert globs_may_overlap(["src/**"], ["src/sub/a.py"])
    assert globs_may_overlap(["src/a.py"], ["src/a.py"])
    assert globs_may_overlap([], ["src/a.py"])  # unrestricted overlaps everything


def test_mechanical_gate_preserves_preexisting_dirty_files_and_catches_violations(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)

    # Create pre-existing dirty tracked file AND pre-existing untracked file before worker starts.
    (repo / "src" / "secret.py").write_text("k = 'dirty-before'\n", encoding="utf-8")
    (repo / "notes.tmp").write_text("preexisting untracked\n", encoding="utf-8")

    before = capture_snapshot(repo, audit_logs=["runs/test_access.log"])

    # Worker edits only allowed file src/app.py
    (repo / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    after_ok = capture_snapshot(repo, audit_logs=["runs/test_access.log"])

    delta = compute_delta(before, after_ok)
    assert delta == ["src/app.py"]

    gate_ok = evaluate_gate(
        before,
        after_ok,
        role="worker",
        allow_globs=["src/app.py"],
        deny_globs=["src/secret.py"],
        forbid_commit=True,
    )
    assert gate_ok.passed is True
    assert gate_ok.violations == []

    # Diff excerpt includes modified file and new untracked file
    (repo / "src" / "new_helper.py").write_text("def f():\n    return 42\n", encoding="utf-8")
    excerpt = git_diff_excerpt(repo, ["src/app.py", "src/new_helper.py"])
    assert "src/app.py" in excerpt
    assert "new_helper.py" in excerpt and "+def f():" in excerpt

    # Touching pre-existing dirty forbidden file IS caught via SHA-256 diff!
    (repo / "src" / "secret.py").write_text("k = 'mutated-by-worker'\n", encoding="utf-8")
    # Touching audit log IS caught!
    (repo / "runs" / "test_access.log").write_text("tampered\n", encoding="utf-8")
    after_bad = capture_snapshot(repo, audit_logs=["runs/test_access.log"])

    gate_bad = evaluate_gate(
        before,
        after_bad,
        role="worker",
        allow_globs=["src/**"],
        deny_globs=["src/secret.py"],
        forbid_commit=True,
    )
    assert gate_bad.passed is False
    assert any("forbidden path: src/secret.py" in v for v in gate_bad.violations)
    assert any("audit log changed" in v for v in gate_bad.violations)

    # Reviewer modifying even 1 file fails closed
    gate_rev = evaluate_gate(before, after_ok, role="reviewer", forbid_commit=True)
    assert gate_rev.passed is False
    assert any("Read-only role 'reviewer' modified" in v for v in gate_rev.violations)


def test_mechanical_gate_catches_unauthorized_commit(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    before = capture_snapshot(repo)
    (repo / "src" / "app.py").write_text("x = 99\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "src/app.py"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "sneaky"], check=True, capture_output=True)
    after = capture_snapshot(repo)

    g_forbid = evaluate_gate(before, after, role="worker", allow_globs=["src/app.py"], forbid_commit=True)
    assert g_forbid.passed is False
    assert any("Unauthorized git commit" in v for v in g_forbid.violations)

    g_allow = evaluate_gate(before, after, role="worker", allow_globs=["src/app.py"], forbid_commit=False)
    assert g_allow.passed is True


def test_untracked_python_caches_do_not_fail_reviewer_or_worker_gates(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    before = capture_snapshot(repo)

    # Simulate running pytest inside a repo without a .gitignore
    (repo / "src" / "__pycache__").mkdir(exist_ok=True)
    (repo / "src" / "__pycache__" / "app.cpython-311.pyc").write_bytes(b"\x00\x01")
    (repo / ".pytest_cache" / "v" / "cache").mkdir(parents=True, exist_ok=True)
    (repo / ".pytest_cache" / "v" / "cache" / "nodeids").write_text("[]\n", encoding="utf-8")

    after = capture_snapshot(repo)
    gate_rev = evaluate_gate(before, after, role="reviewer", forbid_commit=True)
    assert gate_rev.passed is True
    assert gate_rev.touched_files == []


def test_staged_changes_in_diff_excerpt_non_git_fail_closed_and_verify_runner(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "src" / "app.py").write_text("x = 42\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "src/app.py"], check=True, capture_output=True)
    excerpt = git_diff_excerpt(repo, ["src/app.py"])
    assert "+x = 42" in excerpt

    # Non-git directory fails closed when scope/read-only gate is expected
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    b = capture_snapshot(non_git)
    a = capture_snapshot(non_git)
    g_fail = evaluate_gate(b, a, role="worker", allow_globs=["a.py"])
    assert g_fail.passed is False
    assert any("not a git repository" in v for v in g_fail.violations)
    g_opt = evaluate_gate(b, a, role="worker", allow_globs=["a.py"], allow_non_git=True)
    assert g_opt.passed is True

    # Local verification runner captures pass and fail cleanly
    vr_ok = run_verify_commands(repo, ['python -c "assert 1 + 1 == 2"'])
    assert vr_ok.passed is True
    vr_bad = run_verify_commands(repo, ['python -c "import sys; sys.stderr.write(\'boom\\n\'); sys.exit(2)"'])
    assert vr_bad.passed is False
    assert vr_bad.results[0]["exit_code"] == 2
    assert "boom" in vr_bad.results[0]["stderr_tail"]
