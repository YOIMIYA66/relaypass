"""Regression tests for the v1.4.0 completion and doctor CLI wiring."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from relaypass import cli, doctor, doctor_fix
from relaypass.store import JobStore

SHELLS = ("bash", "zsh", "powershell", "pwsh")


def _mock_backends(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_probe(
        names: list[str] | None = None, *, binaries: dict[str, str] | None = None
    ) -> dict[str, Any]:
        targets = names or ["fake"]
        return {
            "backends": {
                name: {
                    "backend": name,
                    "available": True,
                    "binary": binaries.get(name) if binaries else None,
                }
                for name in targets
            }
        }

    monkeypatch.setattr(doctor, "probe_backends", fake_probe)


@pytest.mark.parametrize("shell", SHELLS)
def test_completions_writes_raw_script(shell: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["completions", shell]) == 0
    output = capsys.readouterr().out
    for command in ("completions", "init", "watch"):
        assert command in output


@pytest.mark.parametrize("shell", SHELLS)
def test_completions_emits_pretty_json(shell: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["completions", shell, "--json", "--pretty"]) == 0
    output = capsys.readouterr().out
    payload = json.loads(output)
    assert payload["shell"] == ("powershell" if shell == "pwsh" else shell)
    assert payload["prog"] == "relaypass"
    assert payload["install_hint"]
    for command in ("completions", "init", "watch"):
        assert command in payload["script"]
    assert output.startswith('{\n  "shell"')


def test_completions_rejects_unsafe_prog(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["completions", "bash", "--prog", "bad;cmd"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "invalid_args"


def test_probe_cache_remediation_uses_matching_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JobStore(tmp_path / "state")
    cache_path = store.root / "probe_cache.json"
    cache_path.write_text("{not-json", encoding="utf-8")
    original_lock = doctor_fix.file_lock
    acquired: list[tuple[Path, float]] = []

    @contextmanager
    def recording_lock(
        path: Path, *, timeout: float = 15.0, stale_after: float = 300.0
    ) -> Iterator[None]:
        acquired.append((path, timeout))
        with original_lock(path, timeout=timeout, stale_after=stale_after):
            yield

    monkeypatch.setattr(doctor_fix, "file_lock", recording_lock)
    result = doctor_fix.remediate_state(store)

    assert result["changed"] is True
    assert acquired == [(cache_path.with_name(cache_path.name + ".lock"), 2.0)]
    assert not cache_path.exists()


def test_doctor_fix_dry_run_and_fix_corrupt_probe_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _mock_backends(monkeypatch)
    store = JobStore(tmp_path / "state")
    cache_path = store.root / "probe_cache.json"
    cache_path.write_text("{not-json", encoding="utf-8")
    args = ["doctor", "--state-dir", str(store.root), "--cwd", str(tmp_path), "--backend", "fake", "--no-cache"]

    assert cli.main([*args, "--fix-dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["remediation"]["dry_run"] is True
    assert preview["remediation"]["changed"] is False
    assert cache_path.read_text(encoding="utf-8") == "{not-json"

    assert cli.main([*args, "--fix"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["remediation"]["changed"] is True
    assert not cache_path.exists()


def test_doctor_fix_dry_run_and_fix_missing_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _mock_backends(monkeypatch)
    store = JobStore(tmp_path / "state")
    shutil.rmtree(store.root)
    monkeypatch.setattr(cli, "_resolve_store", lambda args: (store, {}))
    args = ["doctor", "--cwd", str(tmp_path), "--backend", "fake", "--no-cache"]

    assert cli.main([*args, "--fix-dry-run"]) == 1
    preview = json.loads(capsys.readouterr().out)
    assert preview["remediation"]["dry_run"] is True
    assert preview["remediation"]["changed"] is False
    assert not store.root.exists()

    assert cli.main([*args, "--fix"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["remediation"]["changed"] is True
    assert store.root.is_dir()
