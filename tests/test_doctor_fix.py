"""Regression tests for fail-closed doctor state remediation."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
from typing import Any

import pytest

from relaypass import doctor, doctor_fix
from relaypass.doctor import run_doctor
from relaypass.doctor_fix import remediate_state
from relaypass.process import get_process_born
from relaypass.store import JobStore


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


def _action(result: dict[str, Any], name: str) -> dict[str, Any]:
    return next(item for item in result["applied"] if item["action"] == name)


@pytest.mark.parametrize("dry_run", [True, False])
def test_missing_state_dir_dry_run_and_real_doctor_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    store = JobStore(tmp_path / "state")
    shutil.rmtree(store.root)
    _mock_backends(monkeypatch)

    if dry_run:
        result = remediate_state(store, dry_run=True)
        assert _action(result, "create_state_dir")["status"] == "would_apply"
        assert result["changed"] is False
        assert not store.root.exists()
        return

    report = run_doctor(store, cwd=tmp_path, backends=["fake"], use_cache=False, fix=True)

    assert store.root.is_dir()
    assert report["status"] in {"ok", "warn"}
    assert report["state"]["exists"] is True
    assert report["state"]["writable"] is True
    assert _action(report["remediation"], "create_state_dir")["status"] == "applied"
    assert report["remediation"]["changed"] is True


def test_stale_slot_is_pruned_without_changing_live_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JobStore(tmp_path / "state")
    live_slot = {
        "pid": os.getpid(),
        "born": get_process_born(os.getpid()),
        "role": "worker",
        "allow_globs": ["src/**"],
    }
    active = {
        "job-dead": {"pid": 424242, "born": 123, "role": "worker"},
        "job-live": live_slot,
    }
    store.active_path.write_text(json.dumps(active), encoding="utf-8")
    monkeypatch.setattr(doctor_fix, "pid_alive", lambda pid: pid == os.getpid())

    result = remediate_state(store)

    remaining = json.loads(store.active_path.read_text(encoding="utf-8"))
    assert remaining == {"job-live": live_slot}
    assert remaining["job-live"] == live_slot
    assert _action(result, "prune_stale_slots")["removed_slots"] == ["job-dead"]
    assert result["changed"] is True


def test_stale_slot_dry_run_preserves_active_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JobStore(tmp_path / "state")
    store.active_path.write_text(json.dumps({"job-dead": {"pid": 424242, "born": 123}}), encoding="utf-8")
    before = store.active_path.read_bytes()
    monkeypatch.setattr(doctor_fix, "pid_alive", lambda pid: False)

    result = remediate_state(store, dry_run=True)

    assert _action(result, "prune_stale_slots")["status"] == "would_apply"
    assert result["changed"] is False
    assert store.active_path.read_bytes() == before


@pytest.mark.parametrize("payload", ["{not-json", "[]"])
def test_corrupt_active_json_is_backed_up_and_reset(tmp_path: Path, payload: str) -> None:
    store = JobStore(tmp_path / "state")
    store.active_path.write_text(payload, encoding="utf-8")

    result = remediate_state(store)

    action = _action(result, "reset_corrupt_active")
    backup = Path(action["backup"])
    assert backup.name.startswith("active.json.corrupt.")
    assert backup.read_text(encoding="utf-8") == payload
    assert json.loads(store.active_path.read_text(encoding="utf-8")) == {}
    assert action["status"] == "applied"


def test_corrupt_active_json_dry_run_makes_no_backup(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    store.active_path.write_text("{not-json", encoding="utf-8")

    result = remediate_state(store, dry_run=True)

    assert _action(result, "reset_corrupt_active")["status"] == "would_apply"
    assert store.active_path.read_text(encoding="utf-8") == "{not-json"
    assert list(store.root.glob("active.json.corrupt.*")) == []
    assert result["changed"] is False


@pytest.mark.parametrize("dry_run", [True, False])
def test_corrupt_probe_cache_removal_honors_dry_run(tmp_path: Path, dry_run: bool) -> None:
    store = JobStore(tmp_path / "state")
    path = store.root / "probe_cache.json"
    path.write_text("{not-json", encoding="utf-8")

    result = remediate_state(store, dry_run=dry_run)

    action = _action(result, "clear_corrupt_probe_cache")
    assert action["status"] == ("would_apply" if dry_run else "applied")
    assert path.exists() is dry_run
    assert result["changed"] is not dry_run


def test_valid_probe_cache_is_untouched(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    path = store.root / "probe_cache.json"
    payload = {"schema_version": 1, "entries": {"fake": {"result": {"available": True}}}}
    path.write_text(json.dumps(payload), encoding="utf-8")
    before = path.read_bytes()

    result = remediate_state(store)

    assert result == {"dry_run": False, "applied": [], "skipped": [], "changed": False}
    assert path.read_bytes() == before


def test_fix_never_deletes_or_alters_existing_jobs(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    job_dir = store.jobs_dir / "job-keep"
    rounds = job_dir / "rounds" / "round_01"
    rounds.mkdir(parents=True)
    (job_dir / "job.json").write_text('{"job_id": "job-keep"}\n', encoding="utf-8")
    (rounds / "response.md").write_text("keep me\n", encoding="utf-8")
    before = {
        str(path.relative_to(store.jobs_dir)): path.read_bytes()
        for path in store.jobs_dir.rglob("*")
        if path.is_file()
    }
    store.active_path.write_text("{not-json", encoding="utf-8")

    result = remediate_state(store)

    after = {
        str(path.relative_to(store.jobs_dir)): path.read_bytes()
        for path in store.jobs_dir.rglob("*")
        if path.is_file()
    }
    assert after == before
    assert rounds.is_dir()
    assert result["changed"] is True


def test_symlinked_state_dir_is_skipped_without_touching_target(tmp_path: Path) -> None:
    target = tmp_path / "outside"
    target.mkdir()
    protected = target / "active.json"
    protected.write_text("{not-json", encoding="utf-8")
    store = JobStore(tmp_path / "state")
    shutil.rmtree(store.root)
    try:
        store.root.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    result = remediate_state(store)

    assert result["applied"] == []
    assert result["changed"] is False
    assert result["skipped"][0]["action"] == "create_state_dir"
    assert result["skipped"][0]["reason"] == "unsafe_path"
    assert protected.read_text(encoding="utf-8") == "{not-json"
    assert not (target / "active.lock").exists()
    assert not (target / "probe_cache.json").exists()


def test_symlinked_active_json_is_skipped_without_touching_target(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    target = tmp_path / "outside-active.json"
    target.write_text('{"job-dead": {"pid": 424242}}', encoding="utf-8")
    before = target.read_bytes()
    store.active_path.unlink(missing_ok=True)
    try:
        store.active_path.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    result = remediate_state(store)

    skipped = next(item for item in result["skipped"] if item["action"] == "prune_stale_slots")
    assert skipped["reason"] == "unsafe_path"
    assert result["changed"] is False
    assert target.read_bytes() == before
    assert store.active_path.is_symlink()


def test_non_directory_state_path_aborts_all_remediation(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    shutil.rmtree(store.root)
    store.root.write_text("not a directory", encoding="utf-8")

    result = remediate_state(store)

    assert result["applied"] == []
    assert result["changed"] is False
    assert result["skipped"][0]["reason"] == "unsafe_path"
    assert store.root.read_text(encoding="utf-8") == "not a directory"
