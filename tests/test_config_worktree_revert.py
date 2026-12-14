"""Tests for P2 features: .relaypass.toml profiles, --worktree isolation, and safe revert."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from relaypass.cli import main as cli_main
from relaypass.config import merge_cli_overrides, resolve_config
from relaypass.core import RelayError
from relaypass.policy_worktree import detect_git_worktree_context, resolve_worktree_decision
from relaypass.runner_worker import start_job as worker_start_job
from relaypass.store import JobStore
from relaypass import policy as policy_mod
import relaypass.runner as runner_mod
import relaypass.runner_cycle as cycle_mod


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "src" / "dirty_before.py").write_text("v = 'clean-head'\n", encoding="utf-8")
    (repo / "runs").mkdir(exist_ok=True)
    (repo / "runs" / "test_access.log").write_text("sealed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict]:
    rc = cli_main(argv)
    out = capsys.readouterr().out
    return rc, json.loads(out)


def test_toml_config_layering_profiles_and_cli_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    global_cfg = tmp_path / "global.toml"
    global_cfg.write_text(
        '[defaults]\n'
        'backend = "fake"\n'
        'deny = ["secrets/**"]\n'
        'max_concurrent = 3\n\n'
        '[profiles.fast]\n'
        'model = "global-fast"\n'
        'enforce_verify = true\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_CONFIG", str(global_cfg))

    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / ".relaypass.toml").write_text(
        '[defaults]\n'
        'deny = ["data/sealed/**"]\n'
        'audit_logs = ["runs/test_access.log"]\n'
        'allow = ["src/calc.py"]\n\n'
        '[profiles.fast]\n'
        'model = "repo-fast"\n'
        'reviewer_model = "repo-rev"\n',
        encoding="utf-8",
    )

    bundle = resolve_config(cwd=repo, profile="fast")
    res = bundle["resolved"]
    assert res["backend"] == "fake"
    assert res["model"] == "repo-fast"
    assert res["reviewer_model"] == "repo-rev"
    assert res["enforce_verify"] is True
    assert res["max_concurrent"] == 3
    # Security-restrictive deny list unions global + repo without dropping protections!
    assert res["deny"] == ["secrets/**", "data/sealed/**"]
    assert res["audit_logs"] == ["runs/test_access.log"]

    merged = merge_cli_overrides(res, {"deny": ["extra/**"], "enforce_verify": False, "model": None})
    assert merged["deny"] == ["secrets/**", "data/sealed/**", "extra/**"]
    assert merged["enforce_verify"] is False
    assert merged["model"] == "repo-fast"

    # Unknown profile fails closed
    with pytest.raises(RelayError) as exc_p:
        resolve_config(cwd=repo, profile="nonexistent")
    assert exc_p.value.code == "profile_not_found"

    # CLI `config show` returns structured profile info
    rc, cfg_out = _run_cli(["config", "show", "--cwd", str(repo), "--profile", "fast"], capsys)
    assert rc == 0
    assert cfg_out["available_profiles"] == ["fast"]
    assert cfg_out["resolved"]["model"] == "repo-fast"

    # Full cycle picks up backend/allow/deny/audit_logs/model cleanly from .relaypass.toml
    script = tmp_path / "profile_cycle.json"
    script.write_text(
        json.dumps([
            {"writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"}, "response": "Done.\nRELAY_STATUS: DONE"},
            {"response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    rc2, cyc = _run_cli(
        [
            "cycle",
            "--quiet",
            "--state-dir",
            str(tmp_path / "state"),
            "--cwd",
            str(repo),
            "--profile",
            "fast",
            "--no-enforce-verify",
            "--brief",
            "Fix add()",
        ],
        capsys,
    )
    assert rc2 == 0
    assert cyc["state"] == "ready_for_final_review"
    assert cyc["model"] == "repo-fast"
    assert cyc["last_review"]["model"] == "repo-rev"


def test_worktree_mode_isolates_main_repo_exports_patch_and_cleans_on_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo)
    # Unrelated dirty file in main repo must stay untouched!
    (repo / "src" / "dirty_before.py").write_text("v = 'user-wip'\n", encoding="utf-8")

    script = tmp_path / "wt.json"
    script.write_text(
        json.dumps([
            {
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
                "response": "Fixed in worktree.\nRELAY_STATUS: DONE",
                "credits": 0.2,
            },
            {
                "response": "Verified.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
                "credits": 0.1,
            },
        ]),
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
            "--worktree",
            "--allow",
            "src/calc.py",
            "--brief",
            "Fix add()",
        ],
        capsys,
    )
    assert rc == 0
    assert res["state"] == "ready_for_final_review"
    wt_path = Path(res["worktree_path"])
    patch_path = Path(res["patch_path"])
    assert wt_path.is_dir()
    assert patch_path.is_file()
    assert "+    return a + b" in patch_path.read_text(encoding="utf-8")
    # Main repo still has original unmodified calc.py and preserved user WIP!
    assert "return a - b" in (repo / "src" / "calc.py").read_text(encoding="utf-8")
    assert (repo / "src" / "dirty_before.py").read_text(encoding="utf-8") == "v = 'user-wip'\n"

    # Accept cleans up the isolated worktree automatically
    rc_acc, acc = _run_cli(["accept", "--state-dir", str(state), res["job_id"], "--note", "merged"], capsys)
    assert rc_acc == 0
    assert acc["acceptance"]["worktree_removed"] is True
    assert not wt_path.exists()


def test_revert_undoes_only_job_touched_files_and_preserves_unrelated_wip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo)

    # Pre-existing unrelated untracked file AND pre-existing dirty tracked file
    (repo / "unrelated_wip.txt").write_text("keep me safe\n", encoding="utf-8")
    (repo / "src" / "dirty_before.py").write_text("v = 'pre-job-dirty'\n", encoding="utf-8")

    # Rogue worker edits clean calc.py, mutates pre-existing dirty_before.py, and creates rogue.txt
    script = tmp_path / "rogue.json"
    script.write_text(
        json.dumps([
            {
                "writes": {
                    "src/calc.py": "def add(a, b):\n    return 999\n",
                    "src/dirty_before.py": "v = 'corrupted-by-worker'\n",
                    "rogue.txt": "uninvited\n",
                },
                "response": "Oops.\nRELAY_STATUS: DONE",
            }
        ]),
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
            "--brief",
            "Fix add()",
        ],
        capsys,
    )
    assert rc == 5
    assert res["state"] == "gate_failed"
    assert (repo / "rogue.txt").is_file()

    # One-click revert restores calc.py to HEAD, restores dirty_before.py to pre-job dirty bytes, deletes rogue.txt, keeps unrelated_wip.txt!
    rc_rev, rev = _run_cli(
        ["revert", "--state-dir", str(state), res["job_id"], "--reason", "gate_failed cleanup"],
        capsys,
    )
    assert rc_rev == 0
    assert rev["state"] == "reverted"
    assert "src/calc.py" in rev["revert"]["restored"]
    assert "src/dirty_before.py" in rev["revert"]["restored"]
    assert "rogue.txt" in rev["revert"]["deleted"]
    assert not (repo / "rogue.txt").exists()
    assert "return a - b" in (repo / "src" / "calc.py").read_text(encoding="utf-8")
    assert (repo / "src" / "dirty_before.py").read_text(encoding="utf-8") == "v = 'pre-job-dirty'\n"
    assert (repo / "unrelated_wip.txt").read_text(encoding="utf-8") == "keep me safe\n"


def test_duplicate_job_id_with_worktree_fails_and_preserves_existing_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo)
    script = tmp_path / "dup.json"
    script.write_text(
        json.dumps([{"writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"}, "response": "Done.\nRELAY_STATUS: DONE"}]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    argv = [
        "start",
        "--quiet",
        "--state-dir",
        str(state),
        "--cwd",
        str(repo),
        "--backend",
        "fake",
        "--worktree",
        "--job-id",
        "dup-1",
        "--allow",
        "src/calc.py",
        "--brief",
        "Fix add()",
    ]

    rc1, res1 = _run_cli(argv, capsys)
    assert rc1 == 0 and res1["state"] == "awaiting_review"
    wt_path = Path(res1["worktree_path"])
    assert "return a + b" in (wt_path / "src" / "calc.py").read_text(encoding="utf-8")
    (wt_path / "uncommitted_wip.txt").write_text("user scratch note\n", encoding="utf-8")

    # Re-using the job id must fail BEFORE touching the live worktree or any slot.
    rc2, res2 = _run_cli(argv, capsys)
    assert rc2 == 1
    assert res2["error"]["code"] == "job_exists"
    assert wt_path.is_dir()
    assert "return a + b" in (wt_path / "src" / "calc.py").read_text(encoding="utf-8")
    assert (wt_path / "uncommitted_wip.txt").read_text(encoding="utf-8") == "user scratch note\n"
    rc_jobs, jobs = _run_cli(["jobs", "--state-dir", str(state)], capsys)
    assert rc_jobs == 0 and jobs["active_count"] == 0

    # Explicit cancel (job is not running) is the only path that removes it.
    rc3, res3 = _run_cli(["cancel", "--state-dir", str(state), "dup-1"], capsys)
    assert rc3 == 0 and res3["cancellation"]["worktree_removed"] is True
    assert not wt_path.exists()


@pytest.mark.parametrize(
    "toml_text,expected_code",
    [
        ('[defaults]\nallow_commit = "false"\n', "config_invalid_type"),
        ("[defaults]\nforbid_commit = 1\n", "config_invalid_type"),
        ('[defaults]\ntimeout = "900"\n', "config_invalid_type"),
        ("[defaults]\ntimeout = 0\n", "config_invalid_type"),
        ("[defaults]\nmax_concurrent = true\n", "config_invalid_type"),
        ("[defaults]\nmax_fix_rounds = -1\n", "config_invalid_type"),
        ('[defaults]\nmax_output_tokens = "8192"\n', "config_invalid_type"),
        ("[defaults]\nmax_output_tokens = 0\n", "config_invalid_type"),
        ("[defaults]\nmax_output_tokens = true\n", "config_invalid_type"),
        ("[defaults]\nmax_model_request_retries = -1\n", "config_invalid_type"),
        ('[defaults]\nmax_model_request_retries = "3"\n', "config_invalid_type"),
        ("[defaults]\nmax_model_request_retries = true\n", "config_invalid_type"),
        ("[defaults]\nbackend = 42\n", "config_invalid_type"),
        ("[defaults]\nallow = [123]\n", "config_invalid_type"),
        ("[defaults]\ndeny = [true]\n", "config_invalid_type"),
        ("[defaults]\ndeny = ['a']\ndeny_globs = ['b']\n", "config_duplicate_key"),
        ("[defaults]\nforbid_commit = true\nallow_commit = false\n", "config_duplicate_key"),
        ("[defaults]\nenforce_verify = 0\n", "config_invalid_type"),
        ("[defaults]\nreview = 0\n", "config_invalid_type"),
        ("[default]\nbackend = \"fake\"\n", "config_unknown_key"),
        ("stray_key = 1\n", "config_unknown_key"),
        ('defaults = "oops"\n', "config_invalid_type"),
        ("[profiles]\nfast = \"oops\"\n", "config_invalid_type"),
        ("[profiles.fast]\ntimeout = true\n", "config_invalid_type"),
    ],
)
def test_strict_toml_validation_fails_closed(tmp_path: Path, toml_text: str, expected_code: str):
    cfg = tmp_path / "bad.toml"
    cfg.write_text(toml_text, encoding="utf-8")
    with pytest.raises(RelayError) as exc:
        resolve_config(config_path=cfg, profile="fast")
    assert exc.value.code == expected_code


def test_strict_toml_accepts_valid_scalars(tmp_path: Path):
    cfg = tmp_path / "good.toml"
    cfg.write_text(
        "[defaults]\nallow_commit = true\nmax_fix_rounds = 0\ntimeout = 900\nbackend = \"fake\"\n"
        "max_output_tokens = 8192\nmax_model_request_retries = 0\nreview = false\n",
        encoding="utf-8",
    )
    res = resolve_config(config_path=cfg)["resolved"]
    assert res["forbid_commit"] is False
    assert res["max_fix_rounds"] == 0
    assert res["timeout"] == 900
    assert res["backend"] == "fake"
    assert res["max_output_tokens"] == 8192
    assert res["max_model_request_retries"] == 0
    assert res["review"] is False

    cfg2 = tmp_path / "good2.toml"
    cfg2.write_text("[defaults]\nmax_output_tokens = 1\nmax_model_request_retries = 5\n", encoding="utf-8")
    res2 = resolve_config(config_path=cfg2)["resolved"]
    assert res2["max_output_tokens"] == 1
    assert res2["max_model_request_retries"] == 5

    # No hardcoded personal defaults: both passthrough settings stay None unless explicitly configured.
    empty = tmp_path / "empty.toml"
    empty.write_text("", encoding="utf-8")
    res_default = resolve_config(config_path=empty)["resolved"]
    assert res_default["backend"] is None
    assert res_default["review"] is True
    assert res_default["max_output_tokens"] is None
    assert res_default["max_model_request_retries"] is None


def test_config_show_reports_invalid_config_as_json_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    cfg = tmp_path / "typo.toml"
    cfg.write_text('[default]\nbackend = "fake"\n', encoding="utf-8")
    rc, out = _run_cli(["config", "show", "--config", str(cfg)], capsys)
    assert rc == 1
    assert out["error"]["code"] == "config_unknown_key"


def test_missing_relaypass_config_env_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    missing = tmp_path / "missing-global.toml"
    monkeypatch.setenv("RELAYPASS_CONFIG", str(missing))

    with pytest.raises(RelayError) as exc:
        resolve_config()

    assert exc.value.code == "config_not_found"
    assert exc.value.message == f"RELAYPASS_CONFIG file not found: {missing.resolve()}"


def test_missing_default_global_config_remains_optional(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("RELAYPASS_CONFIG", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home-without-config"))

    bundle = resolve_config()

    assert bundle["loaded_files"] == []
    assert bundle["resolved"]["deny"] == []


@pytest.mark.parametrize("backends", [[], ["claude", "qoder"]])
def test_probe_binary_requires_exactly_one_backend(
    backends: list[str], capsys: pytest.CaptureFixture[str]
):
    argv = ["probe", "--binary", "custom-cli"]
    for backend in backends:
        argv.extend(["--backend", backend])
    rc, output = _run_cli(argv, capsys)
    assert rc == 1
    assert output["error"]["code"] == "conflicting_args"


@pytest.mark.parametrize("git_helper", [policy_mod._git, policy_mod._git_raw])
def test_git_timeout_is_structured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_helper):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="git", timeout=30)

    monkeypatch.setattr(policy_mod.subprocess, "run", timeout)
    with pytest.raises(RelayError) as exc:
        git_helper(tmp_path, "status")
    assert exc.value.code == "git_timeout"


def test_check_limits_gate_passes():
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(root / "scripts" / "check_limits.py")],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def _init_repo_on_branch(repo: Path, branch: str) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "symbolic-ref", "HEAD", f"refs/heads/{branch}"], check=True, capture_output=True
    )
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


def test_detect_git_worktree_context_reports_branch_and_default(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo_on_branch(repo, "main")

    ctx = detect_git_worktree_context(repo)
    assert ctx["is_git_repo"] is True
    assert ctx["branch"] == "main"
    assert ctx["default_branch"] == "main"
    assert ctx["is_default_branch"] is True
    assert ctx["is_linked_worktree"] is False

    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feature"], check=True, capture_output=True)
    ctx_feature = detect_git_worktree_context(repo)
    assert ctx_feature["branch"] == "feature"
    assert ctx_feature["default_branch"] == "main"
    assert ctx_feature["is_default_branch"] is False


def test_detect_git_worktree_context_handles_non_git_and_linked_worktree(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert detect_git_worktree_context(plain) == {
        "is_git_repo": False,
        "branch": None,
        "default_branch": None,
        "is_default_branch": False,
        "is_linked_worktree": False,
    }

    repo = tmp_path / "repo"
    _init_repo_on_branch(repo, "main")
    linked = tmp_path / "linked-wt"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-b", "linked-task", str(linked)],
        check=True,
        capture_output=True,
    )
    ctx_linked = detect_git_worktree_context(linked)
    assert ctx_linked["is_git_repo"] is True
    assert ctx_linked["branch"] == "linked-task"
    assert ctx_linked["is_linked_worktree"] is True
    assert ctx_linked["is_default_branch"] is False
    # auto never double-nests inside an existing linked task worktree.
    assert resolve_worktree_decision(linked, worktree_mode="auto") == (False, None)
    assert resolve_worktree_decision(linked, worktree_mode="auto", has_peer_writer=True) == (
        True,
        "auto_peer_conflict",
    )

    subprocess.run(["git", "-C", str(repo), "checkout", "--detach"], check=True, capture_output=True)
    ctx_detached = detect_git_worktree_context(repo)
    assert ctx_detached["branch"] is None
    assert ctx_detached["default_branch"] == "main"
    assert ctx_detached["is_default_branch"] is False


def test_resolve_worktree_decision_modes_guards_and_protection(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo_on_branch(repo, "main")

    # Read-only roles never isolate regardless of requested mode.
    assert resolve_worktree_decision(repo, role="readonly", worktree_mode="always") == (False, None)
    assert resolve_worktree_decision(repo, role="reviewer", use_worktree=True) == (False, None)

    with pytest.raises(RelayError) as exc_invalid:
        resolve_worktree_decision(repo, worktree_mode="sometimes")
    assert exc_invalid.value.code == "invalid_args"

    with pytest.raises(RelayError) as exc_conflict:
        resolve_worktree_decision(repo, use_worktree=True, worktree_mode="never")
    assert exc_conflict.value.code == "conflicting_args"

    assert resolve_worktree_decision(repo, worktree_mode="always") == (True, "explicit")
    assert resolve_worktree_decision(repo, use_worktree=True) == (True, "explicit")

    # auto isolates on the default branch, stays put on a task branch, and never double-nests.
    assert resolve_worktree_decision(repo, worktree_mode="auto") == (True, "auto_default_branch")
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feature"], check=True, capture_output=True)
    assert resolve_worktree_decision(repo, worktree_mode="auto") == (False, None)
    assert resolve_worktree_decision(repo, worktree_mode="auto", has_peer_writer=True) == (
        True,
        "auto_peer_conflict",
    )

    # never + protect_default_branch fails loud only on the default branch.
    subprocess.run(["git", "-C", str(repo), "checkout", "main"], check=True, capture_output=True)
    with pytest.raises(RelayError) as exc_protected:
        resolve_worktree_decision(repo, worktree_mode="never", protect_default_branch=True)
    assert exc_protected.value.code == "default_branch_protected"
    subprocess.run(["git", "-C", str(repo), "checkout", "feature"], check=True, capture_output=True)
    assert resolve_worktree_decision(repo, worktree_mode="never", protect_default_branch=True) == (False, None)


def test_resolve_worktree_decision_auto_skips_non_git(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert resolve_worktree_decision(plain, worktree_mode="auto") == (False, None)


def test_start_job_auto_worktree_and_default_branch_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo_on_branch(repo, "main")
    script = tmp_path / "auto.json"
    script.write_text(
        json.dumps([
            {"writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"}, "response": "Done.\nRELAY_STATUS: DONE"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    store = JobStore(state)

    with pytest.raises(RelayError) as exc_protected:
        worker_start_job(
            store,
            cwd=repo,
            brief="Fix add()",
            backend="fake",
            role="worker",
            worktree_mode="never",
            protect_default_branch=True,
            quiet=True,
        )
    assert exc_protected.value.code == "default_branch_protected"

    res = worker_start_job(
        store,
        cwd=repo,
        brief="Fix add()",
        backend="fake",
        role="worker",
        worktree_mode="auto",
        allow_globs=["src/calc.py"],
        quiet=True,
    )
    assert res["state"] == "awaiting_review"
    wt_path = Path(res["worktree_path"])
    assert wt_path.is_dir()
    assert "return a + b" in (wt_path / "src" / "calc.py").read_text(encoding="utf-8")
    # The main repo stayed untouched because auto mode isolated off the default branch.
    assert "return a - b" in (repo / "src" / "calc.py").read_text(encoding="utf-8")


def test_cli_cycle_worktree_mode_flags_thread_through_cycle_seam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo_on_branch(repo, "main")
    script = tmp_path / "cycle.json"
    script.write_text(
        json.dumps([
            {"writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"}, "response": "Done.\nRELAY_STATUS: DONE"},
            {"response": "Verified.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean"},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    monkeypatch.setattr(cycle_mod, "start_job", runner_mod.start_job)

    rc, res = _run_cli(
        [
            "cycle", "--quiet", "--state-dir", str(state), "--cwd", str(repo), "--backend", "fake",
            "--worktree-mode", "never", "--protect-default-branch", "--allow", "src/calc.py", "--brief", "Fix add()",
        ],
        capsys,
    )
    assert rc == 1
    assert res["error"]["code"] == "default_branch_protected"

    rc_ok, res_ok = _run_cli(
        [
            "cycle", "--quiet", "--state-dir", str(state), "--cwd", str(repo), "--backend", "fake",
            "--worktree-mode", "auto", "--protect-default-branch", "--allow", "src/calc.py", "--brief", "Fix add()",
        ],
        capsys,
    )
    assert rc_ok == 0
    assert Path(res_ok["worktree_path"]).is_dir()
    assert "return a - b" in (repo / "src" / "calc.py").read_text(encoding="utf-8")


def test_start_job_auto_worktree_isolates_when_unrestricted_peer_worker_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo_on_branch(repo, "feat/peer-test")
    script = tmp_path / "peer.json"
    script.write_text(
        json.dumps([{"writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"}, "response": "Done.\nRELAY_STATUS: DONE"}]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    store = JobStore(state)
    # Register an active peer worker with NO --allow globs (unrestricted writer).
    store.acquire_slot("peer-unrestricted", cwd=repo, role="worker", allow_globs=[])
    try:
        assert store.has_peer_worker("new-job", cwd=repo) is True
        res = runner_mod.start_job(
            store,
            cwd=repo,
            brief="Fix add()",
            backend="fake",
            role="worker",
            job_id="new-job",
            worktree_mode="auto",
            allow_globs=["src/calc.py"],
            quiet=True,
        )
    finally:
        store.release_slot("peer-unrestricted")
    assert res["state"] == "awaiting_review"
    assert res["worktree_path"] is not None
    assert Path(res["worktree_path"]).is_dir()
    assert "return a - b" in (repo / "src" / "calc.py").read_text(encoding="utf-8")
