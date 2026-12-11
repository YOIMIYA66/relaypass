"""Regression coverage for probe caching, snapshot v2 batching, and adapter plugins."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

import relaypass.adapters as adapters_mod
import relaypass.cli as cli_mod
import relaypass.policy as policy_mod
import relaypass.probe_cache as cache_mod
from relaypass.adapters import ADAPTERS, REAL_BACKENDS, BackendAdapter, get_adapter, list_backends
from relaypass.core import RelayError
from relaypass.probe_cache import probe_backends_cached


@pytest.fixture(autouse=True)
def _reset_external_plugins():
    yield
    adapters_mod.reload_plugins()


def _successful_probe(binary: Path, calls: list[list[str]], *, available: bool = True):
    def probe(names: list[str] | None = None, *, binaries: dict[str, str] | None = None) -> dict[str, Any]:
        del binaries
        targets = names or []
        calls.append(targets)
        return {
            "probed_at": "now",
            "backends": {
                name: {
                    "backend": name,
                    "available": available,
                    "binary": str(binary),
                    "probe_number": len(calls),
                }
                for name in targets
            },
        }

    return probe


def test_cli_probe_no_cache_bypasses_cached_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    state = tmp_path / "state"
    calls: list[tuple[list[str] | None, dict[str, str] | None]] = []

    def live_probe(
        names: list[str] | None = None, *, binaries: dict[str, str] | None = None
    ) -> dict[str, Any]:
        calls.append((names, binaries))
        return {"probed_at": "now", "backends": {"fake": {"backend": "fake", "available": True}}}

    def unexpected_cached(*args: Any, **kwargs: Any) -> None:
        pytest.fail("--no-cache must not invoke probe_backends_cached")

    monkeypatch.setattr(cli_mod, "probe_backends", live_probe)
    monkeypatch.setattr(cli_mod, "probe_backends_cached", unexpected_cached)

    rc = cli_mod.main(["probe", "--no-cache", "--state-dir", str(state), "--backend", "fake"])

    assert rc == 0
    assert calls == [(["fake"], None)]
    assert json.loads(capsys.readouterr().out)["backends"]["fake"]["available"] is True
    assert not state.exists()


def test_cli_doctor_no_cache_disables_probe_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    state = tmp_path / "state"
    captured: dict[str, Any] = {}

    def fake_doctor(
        store: Any, *, cwd: Path | None, backends: list[str] | None, use_cache: bool
    ) -> dict[str, Any]:
        captured.update(state_dir=store.root, cwd=cwd, backends=backends, use_cache=use_cache)
        return {"status": "ok"}

    monkeypatch.setattr(cli_mod, "run_doctor", fake_doctor)

    rc = cli_mod.main(["doctor", "--no-cache", "--state-dir", str(state), "--backend", "fake"])

    assert rc == 0
    assert captured == {"state_dir": state.resolve(), "cwd": None, "backends": ["fake"], "use_cache": False}
    assert json.loads(capsys.readouterr().out)["status"] == "ok"


def test_probe_cache_writes_then_hits_without_calling_probe(tmp_path: Path):
    binary = tmp_path / "fake.exe"
    binary.write_bytes(b"first-binary")
    cache_path = tmp_path / "probe_cache.json"
    calls: list[list[str]] = []
    probe = _successful_probe(binary, calls)
    binaries = {"fake": str(binary)}

    first = probe_backends_cached(["fake"], binaries=binaries, cache_path=cache_path, probe_fn=probe)

    assert first["cache"] == {"enabled": True, "hits": [], "misses": ["fake"]}
    assert calls == [["fake"]]
    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    entry = payload["entries"]["fake"]
    stat = binary.stat()
    assert payload["schema_version"] == 1
    assert entry["binary"] == str(binary.resolve())
    assert entry["size"] == stat.st_size
    assert entry["mtime_ns"] == stat.st_mtime_ns
    assert entry["result"]["probe_number"] == 1

    def unexpected_probe(*args, **kwargs):
        pytest.fail("a valid cache hit must not invoke probe_fn")

    second = probe_backends_cached(["fake"], binaries=binaries, cache_path=cache_path, probe_fn=unexpected_probe)

    assert second["cache"] == {"enabled": True, "hits": ["fake"], "misses": []}
    assert second["backends"] == first["backends"]
    assert calls == [["fake"]]


@pytest.mark.parametrize("fingerprint", ["size", "mtime_ns"])
def test_probe_cache_binary_fingerprint_change_forces_live_probe(tmp_path: Path, fingerprint: str):
    binary = tmp_path / "fake.exe"
    binary.write_bytes(b"abc")
    cache_path = tmp_path / "probe_cache.json"
    calls: list[list[str]] = []
    probe = _successful_probe(binary, calls)
    binaries = {"fake": str(binary)}
    probe_backends_cached(["fake"], binaries=binaries, cache_path=cache_path, probe_fn=probe)

    if fingerprint == "size":
        binary.write_bytes(b"abcd")
    else:
        stat = binary.stat()
        os.utime(binary, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    result = probe_backends_cached(["fake"], binaries=binaries, cache_path=cache_path, probe_fn=probe)

    assert result["cache"]["hits"] == []
    assert result["cache"]["misses"] == ["fake"]
    assert result["backends"]["fake"]["probe_number"] == 2
    assert calls == [["fake"], ["fake"]]


def test_probe_cache_never_caches_unavailable_results(tmp_path: Path):
    binary = tmp_path / "fake.exe"
    binary.write_bytes(b"not-available")
    cache_path = tmp_path / "probe_cache.json"
    calls: list[list[str]] = []
    probe = _successful_probe(binary, calls, available=False)
    binaries = {"fake": str(binary)}

    for _ in range(2):
        result = probe_backends_cached(["fake"], binaries=binaries, cache_path=cache_path, probe_fn=probe)
        assert result["backends"]["fake"]["available"] is False
        assert result["cache"]["misses"] == ["fake"]

    assert calls == [["fake"], ["fake"]]
    assert not cache_path.exists()


def test_probe_cache_use_cache_false_bypasses_existing_entry(tmp_path: Path):
    binary = tmp_path / "fake.exe"
    binary.write_bytes(b"binary")
    cache_path = tmp_path / "probe_cache.json"
    calls: list[list[str]] = []
    probe = _successful_probe(binary, calls)
    binaries = {"fake": str(binary)}
    probe_backends_cached(["fake"], binaries=binaries, cache_path=cache_path, probe_fn=probe)

    result = probe_backends_cached(
        ["fake"], binaries=binaries, cache_path=cache_path, use_cache=False, probe_fn=probe
    )

    assert result["cache"] == {"enabled": False, "hits": [], "misses": ["fake"]}
    assert result["backends"]["fake"]["probe_number"] == 2
    assert calls == [["fake"], ["fake"]]


def test_probe_cache_corrupt_file_and_write_failure_degrade_to_live_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    binary = tmp_path / "fake.exe"
    binary.write_bytes(b"binary")
    cache_path = tmp_path / "probe_cache.json"
    cache_path.write_text("{not-json", encoding="utf-8")
    calls: list[list[str]] = []
    probe = _successful_probe(binary, calls)

    result = probe_backends_cached(["fake"], binaries={"fake": str(binary)}, cache_path=cache_path, probe_fn=probe)

    assert result["backends"]["fake"]["available"] is True
    assert result["cache"]["misses"] == ["fake"]
    assert json.loads(cache_path.read_text(encoding="utf-8"))["schema_version"] == 1

    def fail_replace(*args):
        raise OSError("read-only cache")

    monkeypatch.setattr(cache_mod.os, "replace", fail_replace)
    binary.write_bytes(b"changed")
    recovered = probe_backends_cached(["fake"], binaries={"fake": str(binary)}, cache_path=cache_path, probe_fn=probe)
    assert recovered["backends"]["fake"]["probe_number"] == 2


def test_probe_cache_validates_path_discovery_and_unknown_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    binary = tmp_path / "fake.exe"
    binary.write_bytes(b"binary")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    cache_path = tmp_path / "probe_cache.json"
    calls: list[list[str]] = []
    probe = _successful_probe(binary, calls)
    probe_backends_cached(["fake"], cache_path=cache_path, probe_fn=probe)

    second = probe_backends_cached(
        ["fake"], cache_path=cache_path, probe_fn=lambda *args, **kwargs: pytest.fail("cache should hit")
    )
    assert second["cache"]["hits"] == ["fake"]

    with pytest.raises(RelayError) as exc:
        probe_backends_cached(["unknown"], cache_path=cache_path, probe_fn=probe)
    assert exc.value.code == "unknown_backend"
    assert calls == [["fake"]]


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def _snapshot_repo(repo: Path) -> None:
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    for name, body in {
        "tracked.txt": "original\n",
        "staged.txt": "original\n",
        "old.txt": "rename me\n",
        ".gitignore": "*.secret\n",
    }.items():
        (repo / name).write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    (repo / "tracked.txt").write_text("modified\n", encoding="utf-8")
    (repo / "staged.txt").write_text("staged\n", encoding="utf-8")
    _git(repo, "add", "staged.txt")
    _git(repo, "mv", "old.txt", "renamed.txt")
    (repo / "untracked.txt").write_text("untracked\n", encoding="utf-8")
    (repo / "denied.secret").write_text("ignored\n", encoding="utf-8")


def test_capture_snapshot_v2_matches_v1_with_three_or_four_git_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _snapshot_repo(repo)
    real_git = policy_mod._git
    calls: list[tuple[str, ...]] = []

    def counting_git(cwd: Path, *args: str):
        calls.append(args)
        return real_git(cwd, *args)

    monkeypatch.setattr(policy_mod, "_git", counting_git)
    plain = policy_mod.capture_snapshot(repo)

    assert len(calls) == 3
    assert plain.files == policy_mod._git_status_files(repo)
    assert plain.head == policy_mod._git_head(repo)
    assert plain.files["tracked.txt"]["status"] == " M"
    assert plain.files["staged.txt"]["status"] == "M "
    assert plain.files["untracked.txt"]["status"] == "??"
    assert plain.files["renamed.txt"]["status"].startswith("R")
    assert plain.files["old.txt"]["status"].endswith(":src")
    assert "denied.secret" not in plain.files

    calls.clear()
    denied = policy_mod.capture_snapshot(repo, deny_globs=["*.secret"])
    assert len(calls) == 4
    assert denied.files["denied.secret"]["status"] == "!!"
    assert denied.head == plain.head


def test_capture_snapshot_v2_unborn_and_non_git_call_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _git(unborn, "init")
    plain = tmp_path / "plain"
    plain.mkdir()
    calls: list[tuple[str, ...]] = []
    real_git = policy_mod._git

    def counting_git(cwd: Path, *args: str):
        calls.append(args)
        return real_git(cwd, *args)

    monkeypatch.setattr(policy_mod, "_git", counting_git)
    snapshot = policy_mod.capture_snapshot(unborn)
    assert snapshot.is_git is True
    assert snapshot.head is None
    assert snapshot.files == {}
    assert len(calls) == 3

    calls.clear()
    non_git = policy_mod.capture_snapshot(plain, deny_globs=["*.secret"])
    assert non_git.is_git is False
    assert non_git.head is None
    assert non_git.files == {}
    assert len(calls) == 1


def test_git_status_v2_parses_all_record_kinds(monkeypatch: pytest.MonkeyPatch):
    oid = "a" * 40
    records = [
        f"# branch.oid {oid}",
        "1 .M N... 100644 100644 100644 h h tracked.txt",
        "1 M. N... 100644 100644 100644 h h staged.txt",
        "2 R. N... 100644 100644 100644 h h R100 renamed.txt\0old.txt",
        "u UU N... 100644 100644 100644 100644 h h h conflict.txt",
        "? loose file.txt",
        "? __pycache__/ignored.pyc",
        "! ignored.txt",
    ]
    completed = subprocess.CompletedProcess(["git"], 0, stdout="\0".join(records) + "\0", stderr="")
    monkeypatch.setattr(policy_mod, "_git", lambda *args: completed)
    monkeypatch.setattr(policy_mod, "_status_entry", lambda full, xy: {"status": xy})

    head, files = policy_mod._git_status_v2_and_head(Path("."))

    assert head == oid
    assert {name: meta["status"] for name, meta in files.items()} == {
        "tracked.txt": " M",
        "staged.txt": "M ",
        "old.txt": "R :src",
        "renamed.txt": "R ",
        "conflict.txt": "UU",
        "loose file.txt": "??",
        "ignored.txt": "!!",
    }


class _PluginAdapter(BackendAdapter):
    name = "acme"

    def probe(self, *, binary: str | None = None) -> dict[str, Any]:
        return {"backend": self.name, "available": True, "binary": binary}

    def resolve_model(self, *args, **kwargs) -> tuple[str, str | None]:
        return "default", None

    def run_round(self, **kwargs):
        raise NotImplementedError


class _EntryPoint:
    def __init__(self, name: str, value: Any, loads: list[str]):
        self.name = name
        self.value = value
        self.loads = loads

    def load(self) -> Any:
        self.loads.append(self.name)
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def _mock_entry_points(monkeypatch: pytest.MonkeyPatch, entry_points: list[_EntryPoint]) -> None:
    def discover(*, group: str):
        assert group == "relaypass.adapters"
        return entry_points

    monkeypatch.setattr(adapters_mod.importlib.metadata, "entry_points", discover)
    adapters_mod.reload_plugins()


def test_external_adapter_plugin_is_discovered_and_loaded_lazily(monkeypatch: pytest.MonkeyPatch):
    loads: list[str] = []
    entry_point = _EntryPoint("acme", _PluginAdapter, loads)
    _mock_entry_points(monkeypatch, [entry_point])

    assert "acme" in list_backends()
    assert "acme" in list_backends(include_fake=True)
    assert "acme" in ADAPTERS
    assert "acme" not in REAL_BACKENDS
    assert "fake" not in REAL_BACKENDS
    assert loads == []

    adapter = get_adapter("acme")
    assert isinstance(adapter, _PluginAdapter)
    assert loads == ["acme"]
    assert ADAPTERS["acme"] is adapter
    assert get_adapter("ACME") is adapter
    assert loads == ["acme"]


@pytest.mark.parametrize("name", ["claude", "fake"])
def test_external_plugin_cannot_shadow_builtin(name: str, monkeypatch: pytest.MonkeyPatch):
    loads: list[str] = []
    _mock_entry_points(monkeypatch, [_EntryPoint(name, _PluginAdapter, loads)])

    adapter = get_adapter(name)

    assert adapter.name == name
    assert adapter.__class__.__module__ == f"relaypass.adapters.{name}"
    assert loads == []


def test_invalid_external_adapter_plugin_fails_cleanly(monkeypatch: pytest.MonkeyPatch):
    loads: list[str] = []
    _mock_entry_points(monkeypatch, [_EntryPoint("acme", object(), loads)])

    with pytest.raises(RelayError) as exc:
        get_adapter("acme")

    assert exc.value.code == "invalid_adapter_plugin"
    assert loads == ["acme"]
