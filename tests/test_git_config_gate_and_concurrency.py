"""Regression tests for security-key `.git/config` fingerprinting and `max_concurrent` overrides."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from relaypass import policy as policy_mod
from relaypass import store as store_mod
from relaypass.config import merge_cli_overrides, resolve_config
from relaypass.core import RelayError
from relaypass.policy_gitconfig import hash_shared_git_config, read_current_branch
from relaypass.store import JobStore


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def _gate(cwd: Path, before: policy_mod.WorkspaceSnapshot, after: policy_mod.WorkspaceSnapshot):
    return policy_mod.evaluate_gate(before, after, role="worker", allow_globs=["src/**"])


def test_unrelated_branch_sections_do_not_fail_gate_in_repo_and_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    before = policy_mod.capture_snapshot(repo)
    _git(repo, "config", "branch.other-worktree.remote", "origin")
    _git(repo, "config", "branch.other-worktree.merge", "refs/heads/other-worktree")
    after_add = policy_mod.capture_snapshot(repo)
    gate_add = _gate(repo, before, after_add)
    assert gate_add.passed, gate_add.violations
    assert gate_add.touched_files == []

    _git(repo, "config", "branch.other-worktree.remote", "upstream")
    after_update = policy_mod.capture_snapshot(repo)
    gate_update = _gate(repo, after_add, after_update)
    assert gate_update.passed, gate_update.violations

    _git(repo, "config", "--remove-section", "branch.other-worktree")
    after_delete = policy_mod.capture_snapshot(repo)
    gate_delete = _gate(repo, after_update, after_delete)
    assert gate_delete.passed, gate_delete.violations

    worktree = tmp_path / "worktree"
    _git(repo, "worktree", "add", "-b", "feat/worktree-check", str(worktree))
    wt_before = policy_mod.capture_snapshot(worktree)
    _git(worktree, "config", "branch.other-worktree.remote", "origin")
    _git(worktree, "config", "branch.other-worktree.merge", "refs/heads/other-worktree")
    wt_after = policy_mod.capture_snapshot(worktree)
    gate_wt = _gate(worktree, wt_before, wt_after)
    assert gate_wt.passed, gate_wt.violations


SECURITY_MUTATIONS = [
    ("core.hooksPath", ".githooks"),
    ("core.excludesFile", "C:/tmp/relaypass-ignore"),
    ("core.fsmonitor", "true"),
    ("core.sshCommand", "ssh -v"),
    ("remote.origin.url", "https://example.invalid/repo.git"),
    ("remote.origin.pushurl", "ssh://example.invalid/repo.git"),
    ("filter.lfs.clean", "git-lfs clean -- %f"),
    ("diff.custom.textconv", "custom-conv"),
    ("credential.helper", "store"),
    ("url.https://example.invalid/.insteadOf", "https://mirror.invalid/"),
    ("include.path", "C:/tmp/relaypass-extra.inc"),
    ("includeIf.gitdir:/.path", "C:/tmp/relaypass-conditional.inc"),
]


@pytest.mark.parametrize(("key", "value"), SECURITY_MUTATIONS)
def test_security_relevant_shared_config_mutations_fail_gate(
    tmp_path: Path, key: str, value: str
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    before = policy_mod.capture_snapshot(repo)
    _git(repo, "config", key, value)
    after = policy_mod.capture_snapshot(repo)

    assert after.config_hash != before.config_hash
    gate = _gate(repo, before, after)
    assert gate.passed is False
    assert any(".git/config" in violation for violation in gate.violations)


@pytest.mark.parametrize("key", ["merge", "remote"])
def test_active_branch_section_mutations_fail_gate(tmp_path: Path, key: str) -> None:
    repo = tmp_path / "repo"
    branch = _init_repo(repo)
    before = policy_mod.capture_snapshot(repo)
    _git(repo, "config", f"branch.{branch}.{key}", "refs/heads/evil" if key == "merge" else "origin")
    after = policy_mod.capture_snapshot(repo)

    gate = _gate(repo, before, after)
    assert gate.passed is False
    assert any("branch." in violation or ".git/config" in violation for violation in gate.violations)


def test_config_worktree_arbitrary_key_is_strictly_raw_hashed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "config", "extensions.worktreeConfig", "true")

    before = policy_mod.capture_snapshot(repo)
    _git(repo, "config", "--worktree", "arbitrary.ignored", "1")
    after = policy_mod.capture_snapshot(repo)

    assert after.config_hash != before.config_hash
    gate = _gate(repo, before, after)
    assert gate.passed is False
    assert any(".git/config" in violation for violation in gate.violations)

    worktree = tmp_path / "worktree"
    _git(repo, "worktree", "add", "-b", "feat/wt-config", str(worktree))
    wt_before = policy_mod.capture_snapshot(worktree)
    _git(worktree, "config", "--worktree", "arbitrary.ignored", "2")
    wt_after = policy_mod.capture_snapshot(worktree)
    assert wt_after.config_hash != wt_before.config_hash
    assert _gate(worktree, wt_before, wt_after).passed is False


def test_find_nonfile_drift_distinguishes_shared_and_worktree_config(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    baseline = policy_mod.capture_snapshot(repo).to_dict()
    assert policy_mod.find_nonfile_drift(repo, baseline) == []
    assert policy_mod.find_nonfile_drift(repo, baseline, shared_only=True) == []

    _git(repo, "config", "branch.someone-else.remote", "origin")
    assert policy_mod.find_nonfile_drift(repo, baseline) == []
    assert policy_mod.find_nonfile_drift(repo, baseline, shared_only=True) == []

    _git(repo, "config", "core.fsmonitor", "true")
    full_drift = policy_mod.find_nonfile_drift(repo, baseline)
    shared_drift = policy_mod.find_nonfile_drift(repo, baseline, shared_only=True)
    assert any(".git/config" in message for message in full_drift)
    assert any(".git/config" in message for message in shared_drift)

    _git(repo, "config", "extensions.worktreeConfig", "true")
    worktree_baseline = policy_mod.capture_snapshot(repo).to_dict()
    _git(repo, "config", "--worktree", "arbitrary.ignored", "1")
    full_worktree_drift = policy_mod.find_nonfile_drift(repo, worktree_baseline)
    assert any("config.worktree" in message for message in full_worktree_drift)
    assert policy_mod.find_nonfile_drift(repo, worktree_baseline, shared_only=True) == []


def test_snapshot_config_hash_matches_helper_across_repo_states(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    assert policy_mod.capture_snapshot(repo).config_hash == policy_mod._git_config_hash(repo)

    worktree = tmp_path / "worktree"
    _git(repo, "worktree", "add", "-b", "feat/hash-check", str(worktree))
    worktree_snapshot = policy_mod.capture_snapshot(worktree)
    assert worktree_snapshot.config_hash == policy_mod._git_config_hash(worktree)

    _git(repo, "checkout", "--detach")
    detached_snapshot = policy_mod.capture_snapshot(repo)
    assert detached_snapshot.config_hash == policy_mod._git_config_hash(repo)
    head_path = repo / ".git" / "HEAD"
    assert read_current_branch(head_path) is None

    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _git(unborn, "init")
    unborn_snapshot = policy_mod.capture_snapshot(unborn)
    assert unborn_snapshot.head is None
    assert unborn_snapshot.config_hash == policy_mod._git_config_hash(unborn)


def test_hash_shared_git_config_ignores_unrelated_but_keys_security_sections(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.write_text(
        '[core]\n'
        '\tfilemode = true\n'
        '\tbare\n'
        '[user]\n'
        '\tname = Ignored\n'
        '[branch "main"]\n'
        '\tmerge = refs/heads/main\n'
        '[branch "other"]\n'
        '\tmerge = refs/heads/other\n'
        '[remote "origin"]\n'
        '\turl = https://example.invalid/repo.git\n'
        '\tfetch = +refs/heads/*:refs/remotes/origin/*\n',
        encoding="utf-8",
    )
    baseline = hash_shared_git_config(config, current_branch="main")
    assert baseline is not None and baseline.startswith("sec_v1_")

    config.write_text(
        config.read_text(encoding="utf-8").replace(
            '\tmerge = refs/heads/other\n', '\tmerge = refs/heads/rewritten\n'
        ),
        encoding="utf-8",
    )
    assert hash_shared_git_config(config, current_branch="main") == baseline

    config.write_text(
        config.read_text(encoding="utf-8").replace(
            '\tmerge = refs/heads/main\n', '\tmerge = refs/heads/evil\n'
        ),
        encoding="utf-8",
    )
    assert hash_shared_git_config(config, current_branch="main") != baseline


def test_hash_shared_git_config_missing_symlink_and_malformed_fallbacks(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    assert hash_shared_git_config(missing) is None

    config = tmp_path / "config"
    config.write_text("[core]\n\tbare\n", encoding="utf-8")
    canonical = hash_shared_git_config(config)
    assert canonical is not None and canonical.startswith("sec_v1_")

    config.write_text("not a config line\n", encoding="utf-8")
    malformed = hash_shared_git_config(config)
    assert malformed is not None and malformed.startswith("sec_v1_")
    assert malformed != canonical
    config.write_text("different junk\n", encoding="utf-8")
    assert hash_shared_git_config(config) != malformed

    link = tmp_path / "config-link"
    try:
        link.symlink_to(config)
    except OSError:
        pytest.skip("symlinks unavailable without elevated privileges")
    expected = "sec_v1_" + hashlib.sha256(
        f"symlink:{os.readlink(link)}".encode("utf-8", errors="surrogateescape")
    ).hexdigest()
    assert hash_shared_git_config(link) == expected


def test_relaypass_max_concurrent_env_override_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELAYPASS_MAX_CONCURRENT", raising=False)
    assert store_mod.default_max_concurrent() == 4
    assert JobStore(tmp_path / "state-default").max_concurrent == 4

    monkeypatch.setenv("RELAYPASS_MAX_CONCURRENT", "6")
    assert store_mod.default_max_concurrent() == 6
    assert JobStore(tmp_path / "state-env").max_concurrent == 6
    assert JobStore(tmp_path / "state-arg", max_concurrent=2).max_concurrent == 2

    monkeypatch.setenv("RELAYPASS_MAX_CONCURRENT", "   ")
    assert store_mod.default_max_concurrent() == 4

    for invalid in ("0", "-2", "abc", "1.5", "1_0"):
        monkeypatch.setenv("RELAYPASS_MAX_CONCURRENT", invalid)
        with pytest.raises(RelayError) as exc:
            store_mod.default_max_concurrent()
        assert exc.value.code == "invalid_env"

    monkeypatch.delenv("RELAYPASS_MAX_CONCURRENT", raising=False)
    for invalid_arg in (0, -3, True, "4"):
        with pytest.raises(RelayError) as exc:
            JobStore(tmp_path / "state-invalid", max_concurrent=invalid_arg)  # type: ignore[arg-type]
        assert exc.value.code == "invalid_args"


def test_resolve_config_env_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "global.toml"
    config.write_text("[defaults]\nmax_concurrent = 3\n", encoding="utf-8")
    monkeypatch.setenv("RELAYPASS_CONFIG", str(config))
    monkeypatch.delenv("RELAYPASS_MAX_CONCURRENT", raising=False)

    assert resolve_config()["resolved"]["max_concurrent"] == 3

    monkeypatch.setenv("RELAYPASS_MAX_CONCURRENT", "7")
    resolved = resolve_config()["resolved"]
    assert resolved["max_concurrent"] == 7
    assert merge_cli_overrides(resolved, {"max_concurrent": 5})["max_concurrent"] == 5

    for invalid in ("0", "-2", "abc"):
        monkeypatch.setenv("RELAYPASS_MAX_CONCURRENT", invalid)
        with pytest.raises(RelayError) as exc:
            resolve_config()
        assert exc.value.code == "invalid_env"


def test_job_store_enforces_configured_max_concurrent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state", max_concurrent=6)
    for index in range(6):
        store.acquire_slot(f"readonly-{index}", cwd=repo, role="readonly", allow_globs=[])
    with pytest.raises(RelayError) as exc:
        store.acquire_slot("readonly-6", cwd=repo, role="readonly", allow_globs=[])
    assert exc.value.code == "concurrency_limit"
    assert len(store.active_slots()) == 6

    monkeypatch.setenv("RELAYPASS_MAX_CONCURRENT", "2")
    env_store = JobStore(tmp_path / "state-env")
    env_store.acquire_slot("env-1", cwd=repo, role="readonly", allow_globs=[])
    env_store.acquire_slot("env-2", cwd=repo, role="readonly", allow_globs=[])
    with pytest.raises(RelayError) as env_exc:
        env_store.acquire_slot("env-3", cwd=repo, role="readonly", allow_globs=[])
    assert env_exc.value.code == "concurrency_limit"
