"""Offline unit and CLI tests for the fail-closed job directory garbage collector."""

from __future__ import annotations

import json
import os
import stat
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from relaypass.cli import main as cli_main
from relaypass.core import RelayError
from relaypass.prune import prune_jobs
from relaypass.store import JobStore

NOW = float(int(time.time()))  # whole seconds so ISO job stamps compare exactly
DAY = 86400.0


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "state")


def _write_job(
    store: JobStore,
    job_id: str,
    *,
    state: str = "done",
    age_days: float = 1.0,
    worktree_path: str | None = None,
    payload: str | None = None,
    dir_mtime: float | None = None,
) -> Path:
    path = store.jobs_dir / job_id
    path.mkdir(parents=True, exist_ok=True)
    if payload is not None:
        (path / "job.json").write_text(payload, encoding="utf-8")
    else:
        stamp = _iso(NOW - age_days * DAY)
        data = {
            "job_id": job_id,
            "created_at": stamp,
            "updated_at": stamp,
            "state": state,
            "worktree_path": worktree_path,
        }
        (path / "job.json").write_text(json.dumps(data), encoding="utf-8")
    (path / "artifact.txt").write_text("x" * 32, encoding="utf-8")
    if dir_mtime is not None:
        os.utime(path, (dir_mtime, dir_mtime))
    return path


def _pruned_ids(result: dict) -> set[str]:
    return {entry["job_id"] for entry in result["pruned"]}


def _protected_reasons(result: dict) -> dict[str, str]:
    return {entry["job_id"]: entry["reason"] for entry in result["protected"]}


def test_default_policy_applies_keep_last_and_age(tmp_path: Path):
    store = _store(tmp_path)
    for index in range(1, 23):
        _write_job(store, f"job-{index:02d}", age_days=float(index))

    result = prune_jobs(store, now=NOW)

    assert result["keep_last"] == 20
    assert result["older_than_days"] == 7.0
    assert result["total_scanned"] == 22
    assert result["pruned_count"] == 15
    assert result["kept_count"] == 7
    assert result["protected_count"] == 0
    assert _pruned_ids(result) == {f"job-{index:02d}" for index in range(8, 23)}
    assert not (store.jobs_dir / "job-22").exists()
    assert (store.jobs_dir / "job-07").exists()


def test_keep_last_only_does_not_impose_age_filter(tmp_path: Path):
    store = _store(tmp_path)
    _write_job(store, "job-new", age_days=100.0)
    _write_job(store, "job-mid", age_days=200.0)
    _write_job(store, "job-old", age_days=300.0)

    result = prune_jobs(store, keep_last=1, now=NOW)

    assert result["older_than_days"] is None
    assert result["pruned_count"] == 2
    assert _pruned_ids(result) == {"job-mid", "job-old"}
    assert (store.jobs_dir / "job-new").exists()


def test_older_than_days_only_does_not_impose_keep_last(tmp_path: Path):
    store = _store(tmp_path)
    for index in range(25):
        _write_job(store, f"job-{index:02d}", age_days=1.0)

    result = prune_jobs(store, older_than_days=0.5, now=NOW)

    assert result["keep_last"] is None
    assert result["pruned_count"] == 25
    assert result["kept_count"] == 0
    assert list(store.jobs_dir.iterdir()) == []


def test_both_filters_prune_the_union(tmp_path: Path):
    store = _store(tmp_path)
    for index in range(1, 6):
        _write_job(store, f"job-{index}", age_days=float(index))

    result = prune_jobs(store, keep_last=3, older_than_days=2.5, now=NOW)

    assert _pruned_ids(result) == {"job-3", "job-4", "job-5"}
    assert result["kept_count"] == 2


def test_keep_last_zero_prunes_every_eligible_job(tmp_path: Path):
    store = _store(tmp_path)
    _write_job(store, "job-a", age_days=1.0)
    _write_job(store, "job-b", age_days=2.0)

    result = prune_jobs(store, keep_last=0, now=NOW)

    assert result["pruned_count"] == 2
    assert list(store.jobs_dir.iterdir()) == []


def test_dry_run_reports_bytes_without_deleting(tmp_path: Path):
    store = _store(tmp_path)
    _write_job(store, "job-new", age_days=1.0)
    _write_job(store, "job-old", age_days=2.0)

    preview = prune_jobs(store, keep_last=1, dry_run=True, now=NOW)

    assert preview["dry_run"] is True
    assert preview["pruned_count"] == 1
    assert preview["reclaimed_bytes"] > 0
    assert _pruned_ids(preview) == {"job-old"}
    assert (store.jobs_dir / "job-old").exists()

    applied = prune_jobs(store, keep_last=1, now=NOW)

    assert applied["dry_run"] is False
    assert applied["reclaimed_bytes"] == preview["reclaimed_bytes"]
    assert applied["errors"] == []
    assert not (store.jobs_dir / "job-old").exists()


def test_unreadable_active_json_aborts_without_deleting(tmp_path: Path):
    store = _store(tmp_path)
    _write_job(store, "job-a", age_days=30.0)
    store.active_path.write_text("{not json", encoding="utf-8")

    with pytest.raises(RelayError) as excinfo:
        prune_jobs(store, keep_last=0, now=NOW)

    assert excinfo.value.code == "active_slots_unreadable"
    assert (store.jobs_dir / "job-a").exists()


def test_non_dict_active_json_aborts_without_deleting(tmp_path: Path):
    store = _store(tmp_path)
    _write_job(store, "job-a", age_days=30.0)
    store.active_path.write_text("[]", encoding="utf-8")

    with pytest.raises(RelayError) as excinfo:
        prune_jobs(store, keep_last=0, now=NOW)

    assert excinfo.value.code == "active_slots_unreadable"
    assert (store.jobs_dir / "job-a").exists()


def test_active_slot_is_always_protected(tmp_path: Path):
    store = _store(tmp_path)
    _write_job(store, "job-active", state="done", age_days=30.0)
    _write_job(store, "job-idle", state="done", age_days=30.0)
    store.active_path.write_text(json.dumps({"job-active": {"pid": 4242, "role": "worker"}}), encoding="utf-8")

    result = prune_jobs(store, keep_last=0, older_than_days=0.0, include_active_states=True, now=NOW)

    assert _protected_reasons(result) == {"job-active": "active_slot"}
    assert _pruned_ids(result) == {"job-idle"}
    assert (store.jobs_dir / "job-active").exists()


def test_live_worktree_is_protected_but_dead_path_is_prunable(tmp_path: Path):
    store = _store(tmp_path)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _write_job(store, "job-live", age_days=30.0, worktree_path=str(worktree))
    _write_job(store, "job-dead", age_days=30.0, worktree_path=str(tmp_path / "missing-worktree"))

    result = prune_jobs(store, keep_last=0, now=NOW)

    assert _protected_reasons(result) == {"job-live": "live_worktree"}
    assert _pruned_ids(result) == {"job-dead"}
    assert worktree.exists()


def test_running_and_cancelling_states_are_protected(tmp_path: Path):
    store = _store(tmp_path)
    _write_job(store, "job-running", state="running", age_days=30.0)
    _write_job(store, "job-cancelling", state="cancelling", age_days=30.0)
    _write_job(store, "job-accepted", state="accepted", age_days=30.0)

    result = prune_jobs(store, keep_last=0, now=NOW)

    assert _protected_reasons(result) == {
        "job-running": "running_state",
        "job-cancelling": "running_state",
    }
    assert _pruned_ids(result) == {"job-accepted"}


def test_include_active_states_still_protects_slots_and_worktrees(tmp_path: Path):
    store = _store(tmp_path)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _write_job(store, "job-running", state="running", age_days=30.0)
    _write_job(store, "job-live", state="running", age_days=30.0, worktree_path=str(worktree))
    store.active_path.write_text(json.dumps({"job-live": {"pid": 4242}}), encoding="utf-8")

    result = prune_jobs(store, keep_last=0, include_active_states=True, now=NOW)

    assert _pruned_ids(result) == {"job-running"}
    assert _protected_reasons(result) == {"job-live": "active_slot"}


def test_recent_unreadable_job_json_is_protected(tmp_path: Path):
    store = _store(tmp_path)
    _write_job(store, "job-list", payload="[]", dir_mtime=NOW - 60.0)
    _write_job(store, "job-broken", payload="{oops", dir_mtime=NOW - 60.0)

    result = prune_jobs(store, keep_last=0, now=NOW)

    assert _protected_reasons(result) == {
        "job-list": "recent_unreadable",
        "job-broken": "recent_unreadable",
    }
    assert result["pruned_count"] == 0
    assert (store.jobs_dir / "job-list").exists()


def test_old_unreadable_job_json_is_prunable(tmp_path: Path):
    store = _store(tmp_path)
    _write_job(store, "job-stale", payload="{oops", dir_mtime=NOW - 5000.0)

    result = prune_jobs(store, keep_last=0, now=NOW)

    assert result["protected_count"] == 0
    assert _pruned_ids(result) == {"job-stale"}
    assert result["pruned"][0]["state"] == "unknown"
    assert not (store.jobs_dir / "job-stale").exists()


def test_missing_job_json_follows_recency_rule(tmp_path: Path):
    store = _store(tmp_path)
    recent = store.jobs_dir / "job-fresh"
    recent.mkdir()
    os.utime(recent, (NOW - 30.0, NOW - 30.0))

    result = prune_jobs(store, keep_last=0, now=NOW)

    assert _protected_reasons(result) == {"job-fresh": "recent_unreadable"}
    assert recent.exists()


def test_symlinked_entries_are_skipped_and_never_followed(tmp_path: Path):
    store = _store(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "keep.txt"
    victim.write_text("do not delete", encoding="utf-8")
    link = store.jobs_dir / "job-link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available in this environment")

    result = prune_jobs(store, keep_last=0, older_than_days=0.0, now=NOW)

    assert _protected_reasons(result) == {"job-link": "symlink"}
    assert result["pruned_count"] == 0
    assert link.is_symlink()
    assert victim.read_text(encoding="utf-8") == "do not delete"


def test_non_directory_entries_are_left_alone(tmp_path: Path):
    store = _store(tmp_path)
    stray = store.jobs_dir / "notes.txt"
    stray.write_text("stray", encoding="utf-8")
    _write_job(store, "job-a", age_days=1.0)

    result = prune_jobs(store, keep_last=0, now=NOW)

    assert result["total_scanned"] == 2
    assert result["pruned_count"] == 1
    assert stray.exists()


def test_read_only_file_inside_job_dir_is_deleted(tmp_path: Path):
    store = _store(tmp_path)
    job_dir = _write_job(store, "job-a", age_days=30.0)
    locked = job_dir / "readonly.bin"
    locked.write_bytes(b"locked")
    os.chmod(locked, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)

    result = prune_jobs(store, keep_last=0, now=NOW)

    assert result["errors"] == []
    assert result["pruned_count"] == 1
    assert not job_dir.exists()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"keep_last": -1},
        {"keep_last": 1.5},
        {"older_than_days": -0.5},
        {"older_than_days": float("nan")},
        {"older_than_days": float("inf")},
    ],
)
def test_invalid_policy_arguments_are_rejected(tmp_path: Path, kwargs: dict):
    store = _store(tmp_path)
    _write_job(store, "job-a", age_days=30.0)

    with pytest.raises(RelayError) as excinfo:
        prune_jobs(store, now=NOW, **kwargs)

    assert excinfo.value.code == "invalid_args"
    assert (store.jobs_dir / "job-a").exists()


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict]:
    rc = cli_main(argv)
    return rc, json.loads(capsys.readouterr().out)


def test_cli_prune_dry_run_emits_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = _store(tmp_path)
    _write_job(store, "job-new", age_days=1.0)
    _write_job(store, "job-old", age_days=2.0)

    rc, out = _run_cli(["prune", "--state-dir", str(store.root), "--keep-last", "1", "--dry-run"], capsys)

    assert rc == 0
    assert out["dry_run"] is True
    assert out["state_dir"] == str(store.root)
    assert out["keep_last"] == 1
    assert out["older_than_days"] is None
    assert out["pruned_count"] == 1
    assert out["reclaimed_bytes"] > 0
    assert out["errors"] == []
    assert (store.jobs_dir / "job-old").exists()


def test_cli_prune_deletes_and_accepts_max_age_alias(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = _store(tmp_path)
    _write_job(store, "job-fresh", age_days=1.0)
    _write_job(store, "job-stale", age_days=10.0)

    rc, out = _run_cli(["prune", "--state-dir", str(store.root), "--max-age-days", "5", "--pretty"], capsys)

    assert rc == 0
    assert out["dry_run"] is False
    assert out["older_than_days"] == 5.0
    assert _pruned_ids(out) == {"job-stale"}
    assert not (store.jobs_dir / "job-stale").exists()
    assert (store.jobs_dir / "job-fresh").exists()


def test_cli_prune_rejects_invalid_arguments(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = _store(tmp_path)
    _write_job(store, "job-a", age_days=30.0)

    for argv in (
        ["prune", "--state-dir", str(store.root), "--keep-last", "-1"],
        ["prune", "--state-dir", str(store.root), "--older-than-days", "-2"],
        ["prune", "--state-dir", str(store.root), "--keep-last", "abc"],
    ):
        rc, out = _run_cli(argv, capsys)
        assert rc == 1, argv
        assert out["error"]["code"] == "invalid_args", out
    assert (store.jobs_dir / "job-a").exists()


def test_cli_prune_reports_unreadable_active_slots(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = _store(tmp_path)
    _write_job(store, "job-a", age_days=30.0)
    store.active_path.write_text("not-json", encoding="utf-8")

    rc, out = _run_cli(["prune", "--state-dir", str(store.root), "--keep-last", "0"], capsys)

    assert rc == 1
    assert out["error"]["code"] == "active_slots_unreadable"
    assert (store.jobs_dir / "job-a").exists()
