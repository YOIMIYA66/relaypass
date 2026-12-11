"""Behavioral and concurrency coverage for probe and snapshot hot paths."""

from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path

import pytest

import relaypass.policy as policy_mod
from relaypass import runner as runner_mod
from relaypass.adapters import agy as agy_mod
from relaypass.adapters import qoder as qoder_mod
from relaypass.core import RelayError


def test_adapter_registry_is_lazy_and_mapping_compatible():
    code = """
import sys
from relaypass.adapters import ADAPTERS, REAL_BACKENDS, get_adapter, list_backends

real = ["agy", "claude", "codex", "copilot", "cursor", "dsh", "gemini", "grok", "kiro", "opencode", "qoder"]
all_names = real + ["fake"]
modules = [f"relaypass.adapters.{name}" for name in all_names]
assert list(REAL_BACKENDS) == real
assert list_backends() == real
assert list_backends(include_fake=True) == all_names
assert len(ADAPTERS) == len(all_names)
assert list(ADAPTERS) == all_names
assert list(ADAPTERS.keys()) == all_names
assert "claude" in ADAPTERS and "missing" not in ADAPTERS
assert ADAPTERS.get("missing") is None
assert not any(module in sys.modules for module in modules)
fake = get_adapter("fake")
assert fake.name == "fake"
assert ADAPTERS["fake"] is fake
assert ADAPTERS.get("fake") is fake
assert get_adapter("fake") is fake
loaded = {module for module in modules if module in sys.modules}
assert loaded == {"relaypass.adapters.fake"}, loaded
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_probe_backends_runs_concurrently_and_preserves_input_order(monkeypatch: pytest.MonkeyPatch):
    names = ["qoder", "agy", "fake"]
    barrier = threading.Barrier(len(names))
    calls: list[tuple[str, str | None]] = []

    class Adapter:
        def __init__(self, name: str):
            self.name = name

        def probe(self, *, binary: str | None = None):
            calls.append((self.name, binary))
            barrier.wait(timeout=5)
            return {"backend": self.name, "binary": binary}

    adapters = {name: Adapter(name) for name in names}
    monkeypatch.setattr(runner_mod, "get_adapter", adapters.__getitem__)
    binaries = {"qoder": "qoder.exe", "agy": "agy.exe", "fake": "fake.exe"}
    result = runner_mod.probe_backends(names, binaries=binaries)

    assert list(result["backends"]) == names
    assert {name: result["backends"][name]["binary"] for name in names} == binaries
    assert sorted(calls) == sorted(binaries.items())


def test_probe_backends_rejects_unknown_name_before_probing(monkeypatch: pytest.MonkeyPatch):
    probed: list[str] = []

    class Adapter:
        def probe(self, *, binary: str | None = None):
            probed.append("known")
            return {"backend": "known"}

    def resolve(name: str):
        if name == "unknown":
            raise RelayError("unknown_backend", "Unknown backend")
        return Adapter()

    monkeypatch.setattr(runner_mod, "get_adapter", resolve)
    with pytest.raises(RelayError) as exc:
        runner_mod.probe_backends(["known", "unknown"])
    assert exc.value.code == "unknown_backend"
    assert probed == []


def test_probe_backends_single_adapter_skips_thread_pool(monkeypatch: pytest.MonkeyPatch):
    class Adapter:
        def probe(self, *, binary: str | None = None):
            return {"backend": "only", "binary": binary}

    monkeypatch.setattr(runner_mod, "get_adapter", lambda name: Adapter())
    monkeypatch.setattr(
        runner_mod,
        "ThreadPoolExecutor",
        lambda *args, **kwargs: pytest.fail("single probe must not create a thread pool"),
    )
    result = runner_mod.probe_backends(["only"], binaries={"only": "only.exe"})
    assert result["backends"] == {"only": {"backend": "only", "binary": "only.exe"}}


@pytest.mark.parametrize(
    ("module", "adapter_type", "models_arg"),
    [(agy_mod, agy_mod.AgyAdapter, "models"), (qoder_mod, qoder_mod.QoderAdapter, "--list-models")],
)
def test_adapter_probe_runs_version_and_model_calls_concurrently(
    module, adapter_type, models_arg: str, monkeypatch: pytest.MonkeyPatch
):
    barrier = threading.Barrier(2)
    calls: list[str] = []

    def quick_call(binary: str, *args: str, fallback_stderr: bool = False):
        del binary, fallback_stderr
        arg = args[0]
        calls.append(arg)
        if arg in ("--version", models_arg):
            barrier.wait(timeout=5)
        if arg == "--version":
            return "1.2.3"
        if arg == "--help":
            return " ".join(f"--{flag}" for flag in module.REQUIRED_FLAGS)
        assert arg == models_arg
        return "model-a\tModel A\n" if module is agy_mod else "MODEL\nmodel-a\n"

    monkeypatch.setattr(module, "_resolve_binary", lambda explicit=None: "backend.exe")
    monkeypatch.setattr(module, "_quick_call", quick_call)
    result = adapter_type().probe()

    assert sorted(calls) == sorted(["--version", "--help", models_arg])
    assert result["available"] is True
    assert result["version"] == "1.2.3"
    assert result["models"] == ["model-a"]


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def _make_dirty_repo(repo: Path) -> None:
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    for name, body in {
        "tracked.txt": "original\n",
        "old.txt": "rename me\n",
        "hidden.txt": "hidden\n",
        "audit.log": "sealed\n",
        ".gitignore": "*.secret\n",
    }.items():
        (repo / name).write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    (repo / "tracked.txt").write_text("dirty\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("untracked\n", encoding="utf-8")
    (repo / "denied.secret").write_text("ignored\n", encoding="utf-8")
    _git(repo, "mv", "old.txt", "renamed.txt")
    _git(repo, "update-index", "--assume-unchanged", "hidden.txt")


def test_capture_snapshot_matches_helpers_with_bounded_git_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _make_dirty_repo(repo)
    real_git = policy_mod._git
    calls: list[tuple[str, ...]] = []
    lock = threading.Lock()

    def counting_git(cwd: Path, *args: str):
        with lock:
            calls.append(args)
        return real_git(cwd, *args)

    monkeypatch.setattr(policy_mod, "_git", counting_git)
    plain = policy_mod.capture_snapshot(repo, audit_logs=["audit.log"])
    assert len(calls) <= 4
    calls.clear()
    snapshot = policy_mod.capture_snapshot(repo, audit_logs=["audit.log"], deny_globs=["*.secret"])
    assert len(calls) <= 5
    batched = [args for args in calls if args[:2] == ("rev-parse", "--is-inside-work-tree")]
    assert len(batched) == 1
    assert all(path in batched[0] for path in ("info/exclude", "config", "config.worktree"))

    flags = policy_mod._git_index_flags(repo)
    expected_files = policy_mod._git_status_files(repo)
    for rel, flag in flags.items():
        if rel not in expected_files:
            expected_files[rel] = policy_mod._status_entry(repo / rel, f"idx:{flag}")
    expected_files.update(policy_mod._git_ignored_deny_files(repo, ["*.secret"]))
    assert snapshot.files == expected_files
    assert plain.files == {rel: meta for rel, meta in expected_files.items() if rel != "denied.secret"}
    assert snapshot.index_flags == flags == {"hidden.txt": "h"}
    assert snapshot.head == policy_mod._git_head(repo) == plain.head
    assert snapshot.exclude_hash == policy_mod._git_path_hash(repo, "info/exclude")
    assert snapshot.config_hash == policy_mod._git_config_hash(repo)
    assert snapshot.audit_logs == {"audit.log": policy_mod._sha256_file(repo / "audit.log")}
    assert snapshot.files["tracked.txt"]["status"] == " M"
    assert snapshot.files["untracked.txt"]["status"] == "??"
    assert snapshot.files["old.txt"]["status"].endswith(":src")
    assert snapshot.files["renamed.txt"]["status"].startswith("R")
    assert snapshot.files["denied.secret"]["status"] == "!!"
    assert snapshot.files["hidden.txt"]["status"] == "idx:h"


def test_capture_snapshot_handles_unborn_and_non_git_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _git(unborn, "init")
    non_git = tmp_path / "plain"
    non_git.mkdir()
    (non_git / "audit.log").write_text("sealed\n", encoding="utf-8")
    real_git = policy_mod._git
    calls: list[tuple[str, ...]] = []

    def counting_git(cwd: Path, *args: str):
        calls.append(args)
        return real_git(cwd, *args)

    monkeypatch.setattr(policy_mod, "_git", counting_git)
    unborn_snapshot = policy_mod.capture_snapshot(unborn)
    assert unborn_snapshot.is_git is True
    assert unborn_snapshot.head is None
    assert unborn_snapshot.files == {}
    assert len(calls) <= 4

    calls.clear()
    plain_snapshot = policy_mod.capture_snapshot(
        non_git, audit_logs=["audit.log", "missing.log"], deny_globs=["*.secret"]
    )
    assert len(calls) == 1
    assert plain_snapshot.is_git is False
    assert plain_snapshot.head is None
    assert plain_snapshot.files == {}
    assert plain_snapshot.index_flags == {}
    assert plain_snapshot.exclude_hash is None
    assert plain_snapshot.config_hash is None
    assert plain_snapshot.audit_logs == {
        "audit.log": policy_mod._sha256_file(non_git / "audit.log"),
        "missing.log": None,
    }
