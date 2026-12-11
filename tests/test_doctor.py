"""Offline unit and CLI tests for one-shot environment diagnostics."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from relaypass import doctor
from relaypass.cli import main as cli_main
from relaypass.doctor import run_doctor
from relaypass.store import JobStore


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo / "tracked.txt").write_text("content\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "tracked.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)


def _mock_backends(monkeypatch: pytest.MonkeyPatch, *, available: bool = True) -> None:
    def fake_probe(
        names: list[str] | None = None, *, binaries: dict[str, str] | None = None
    ) -> dict[str, Any]:
        targets = names or ["fake"]
        return {
            "backends": {
                name: {
                    "backend": name,
                    "available": available,
                    "binary": binaries.get(name) if binaries else None,
                }
                for name in targets
            }
        }

    monkeypatch.setattr(doctor, "probe_backends", fake_probe)


def _check(report: dict[str, Any], name: str) -> dict[str, Any]:
    return next(check for check in report["checks"] if check["name"] == name)


def test_healthy_environment_passes_every_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    _mock_backends(monkeypatch)

    report = run_doctor(store, cwd=repo, backends=["fake"])

    assert report["status"] == "ok"
    assert all(check["status"] == "pass" for check in report["checks"])
    assert report["recommendations"] == []
    assert report["runtime"]["py_typed"] is True
    assert report["runtime"]["module_entrypoint"] is True
    assert report["git"]["is_git_repo"] is True
    assert report["git"]["has_head_commit"] is True
    assert report["state"]["active_count"] == 0
    assert report["state"]["stale_slot_count"] == 0
    assert report["backends"]["available_count"] == 1
    assert report["backends"]["total_count"] == 1
    assert report["backends"]["available_names"] == ["fake"]
    assert report["backends"]["details"]["fake"]["available"] is True


@pytest.mark.parametrize("payload", ["{not-json", "[]"])
def test_invalid_active_json_fails_report_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: str,
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    store.active_path.write_text(payload, encoding="utf-8")
    _mock_backends(monkeypatch)

    rc = cli_main(["doctor", "--state-dir", str(store.root), "--cwd", str(repo), "--backend", "fake"])
    report = json.loads(capsys.readouterr().out)

    assert rc == 1
    assert report["status"] == "fail"
    assert report["state"]["active_json_valid"] is False
    assert report["state"]["active_error"]
    assert _check(report, "active_slots")["status"] == "fail"
    assert report["recommendations"]


def test_stale_active_slot_warns_without_mutating_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    active = {"job-stale": {"pid": 4242, "born": 123, "role": "worker"}}
    store.active_path.write_text(json.dumps(active), encoding="utf-8")
    before = store.active_path.read_bytes()
    _mock_backends(monkeypatch)
    monkeypatch.setattr(doctor, "pid_alive", lambda pid: False)

    report = run_doctor(store, cwd=repo, backends=["fake"])

    assert report["status"] == "warn"
    assert report["state"]["active_json_valid"] is True
    assert report["state"]["active_count"] == 0
    assert report["state"]["stale_slot_count"] == 1
    assert _check(report, "active_slots")["status"] == "warn"
    assert any("relaypass jobs" in item for item in report["recommendations"])
    assert store.active_path.read_bytes() == before
    assert json.loads(store.active_path.read_text(encoding="utf-8")) == active


@pytest.mark.parametrize(("stale_job_threshold", "large_state_mb"), [(0, 50.0), (20, 0.0)])
def test_disk_usage_warns_and_recommends_prune_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale_job_threshold: int, large_state_mb: float
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    job_dir = store.jobs_dir / "job-old"
    job_dir.mkdir()
    (job_dir / "artifact.bin").write_bytes(b"x" * 32)
    _mock_backends(monkeypatch)

    report = run_doctor(
        store, cwd=repo, stale_job_threshold=stale_job_threshold, large_state_mb=large_state_mb
    )

    assert report["state"]["job_count"] == 1
    assert report["state"]["total_bytes"] == 32
    assert _check(report, "state_disk_usage")["status"] == "warn"
    assert any("relaypass prune --dry-run" in item for item in report["recommendations"])


def test_non_git_directory_warns_but_cli_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    target = tmp_path / "not-a-repo"
    target.mkdir()
    store = JobStore(tmp_path / "state")
    _mock_backends(monkeypatch)

    rc = cli_main(["doctor", "--state-dir", str(store.root), "--cwd", str(target), "--backend", "fake"])
    report = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert report["status"] == "warn"
    assert report["git"]["is_git_repo"] is False
    assert report["git"]["has_head_commit"] is False
    assert _check(report, "git_workspace")["status"] == "warn"


def test_zero_available_backends_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    _mock_backends(monkeypatch, available=False)

    report = run_doctor(store, cwd=repo, backends=["fake"])

    assert report["status"] == "warn"
    assert report["backends"]["available_count"] == 0
    assert report["backends"]["available_names"] == []
    assert _check(report, "backends")["status"] == "warn"
    assert any("relaypass probe" in item for item in report["recommendations"])


def test_cli_doctor_pretty_json_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _mock_backends(monkeypatch)

    rc = cli_main([
        "doctor",
        "--state-dir",
        str(tmp_path / "state"),
        "--cwd",
        str(repo),
        "--backend",
        "fake",
        "--pretty",
    ])
    output = capsys.readouterr().out
    report = json.loads(output)

    assert rc == 0
    assert report["status"] == "ok"
    assert len(output.splitlines()) > 1
    assert '\n  "checked_at"' in output
