"""Tests for atomic JobStore persistence, stale lock eviction, and bounded parallelism slots."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agent_relay.core import RelayError
from agent_relay.process import file_lock, pid_alive
from agent_relay.store import JobStore


def test_pid_alive_and_stale_lock_eviction(tmp_path: Path):
    assert pid_alive(os.getpid()) is True
    assert pid_alive(999_999_991) is False

    lock = tmp_path / "test.lock"
    lock.write_text(json.dumps({"pid": 999_999_991, "created": 1.0}), encoding="utf-8")
    with file_lock(lock, timeout=2.0):
        assert lock.is_file()
    assert not lock.exists()


def test_job_store_crud_and_job_id_validation(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    with pytest.raises(RelayError) as exc:
        store.validate_job_id("../escape")
    assert exc.value.code == "invalid_job_id"

    job = {"job_id": "job-1", "state": "running", "created_at": "2026-01-01T00:00:00Z"}
    store.create_job(job)
    loaded = store.load_job("job-1")
    assert loaded["state"] == "running"

    loaded["state"] = "completed"
    store.save_job(loaded)
    assert store.load_job("job-1")["state"] == "completed"
    assert len(store.list_jobs()) == 1


def test_bounded_parallel_slots_disjoint_overlap_and_dead_pid_eviction(tmp_path: Path):
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    store = JobStore(tmp_path / "state", max_concurrent=3)

    # Disjoint workers on same repo succeed in parallel
    store.acquire_slot("w1", cwd=repo_a, role="worker", allow_globs=["src/a.py"])
    store.acquire_slot("w2", cwd=repo_a, role="worker", allow_globs=["tests/test_a.py"])

    # Overlapping worker on same repo is blocked mechanically
    with pytest.raises(RelayError) as exc_ov:
        store.acquire_slot("w3", cwd=repo_a, role="worker", allow_globs=["src/**"])
    assert exc_ov.value.code == "write_overlap"

    # Readonly / reviewer job on same repo succeeds alongside workers!
    store.acquire_slot("r1", cwd=repo_a, role="readonly", allow_globs=[])

    # Fourth job exceeds max_concurrent=3
    with pytest.raises(RelayError) as exc_lim:
        store.acquire_slot("w4", cwd=repo_b, role="worker", allow_globs=["src/a.py"])
    assert exc_lim.value.code == "concurrency_limit"

    # Releasing one slot allows worker on different worktree with identical allow_globs
    store.release_slot("r1")
    store.acquire_slot("w4", cwd=repo_b, role="worker", allow_globs=["src/a.py"])
    assert set(store.active_slots()) == {"w1", "w2", "w4"}

    # Clean up
    for jid in ("w1", "w2", "w4"):
        store.release_slot(jid)
    assert store.active_slots() == {}

    # Dead PID injected into active.json is auto-evicted
    store.active_path.write_text(
        json.dumps({"ghost": {"pid": 999_999_991, "cwd_key": str(repo_a).casefold(), "role": "worker", "allow_globs": []}}),
        encoding="utf-8",
    )
    assert store.active_slots() == {}
