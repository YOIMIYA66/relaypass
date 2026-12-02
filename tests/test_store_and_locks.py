"""Tests for atomic JobStore persistence, stale lock eviction, and bounded parallelism slots."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from relaypass.core import RelayError
from relaypass.process import file_lock, pid_alive
from relaypass.runner import accept_job, cancel_job, revert_job
from relaypass.store import JobStore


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


def test_release_slot_is_pid_scoped_and_get_active_slot_reports_live_slot(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state")

    assert store.get_active_slot("j1") is None
    store.acquire_slot("j1", cwd=repo, role="worker", allow_globs=["src/**"])
    live = store.get_active_slot("j1")
    assert live is not None and live["pid"] == os.getpid()

    # Another process must not be able to release a slot it does not own.
    store.release_slot("j1", pid=os.getpid() + 1)
    assert set(store.active_slots()) == {"j1"}
    store.release_slot("j1", pid=os.getpid())
    assert store.active_slots() == {}
    store.release_slot("j1", pid=os.getpid())  # releasing a missing slot is a no-op

    # A slot whose PID is dead is reported as inactive and still evictable without a pid.
    store.active_path.write_text(
        json.dumps({"dead": {"pid": 999_999_991, "cwd_key": str(repo).casefold(), "role": "worker", "allow_globs": []}}),
        encoding="utf-8",
    )
    assert store.get_active_slot("dead") is None


def test_accept_cancel_revert_refuse_to_clobber_a_live_running_job(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state")
    store.create_job({
        "job_id": "live-1",
        "state": "awaiting_review",
        "cwd": str(repo),
        "role": "worker",
        "backend": "fake",
        "model": "fake-worker",
        "effort": "high",
    })
    store.acquire_slot("live-1", cwd=repo, role="worker", allow_globs=["src/**"])

    for call in (
        lambda: accept_job(store, job_id="live-1"),
        lambda: cancel_job(store, job_id="live-1"),
        lambda: revert_job(store, job_id="live-1"),
    ):
        with pytest.raises(RelayError) as exc:
            call()
        assert exc.value.code == "job_running"
        assert f"pid={os.getpid()}" in exc.value.message
        assert store.load_job("live-1")["state"] == "awaiting_review"
        assert set(store.active_slots()) == {"live-1"}

    # Once the owning process releases its slot the same operations succeed.
    store.release_slot("live-1", pid=os.getpid())
    assert accept_job(store, job_id="live-1")["state"] == "accepted"


def test_hold_job_claims_atomically_and_blocks_rounds_without_counting_toward_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state", max_concurrent=1)
    other_store = JobStore(tmp_path / "state", max_concurrent=1)  # simulates a separate process

    with store.hold_job("j1", op="cancel"):
        # A round starting for the same job during the mutation is refused atomically (no check/act gap).
        with pytest.raises(RelayError) as exc_round:
            other_store.acquire_slot("j1", cwd=repo, role="worker", allow_globs=["src/**"])
        assert exc_round.value.code == "job_already_running"
        with pytest.raises(RelayError) as exc_mut:
            with other_store.hold_job("j1", op="revert"):
                pass
        assert exc_mut.value.code == "job_running"
        assert other_store.get_active_slot("j1")["pid"] == os.getpid()
        # Unrelated jobs are not blocked and the admin claim does not consume a concurrency slot.
        other_store.acquire_slot("j2", cwd=repo, role="worker", allow_globs=["src/**"])
        other_store.release_slot("j2", pid=os.getpid())

    assert store.get_active_slot("j1") is None
    # A claim is always released, even when the mutation fails.
    with pytest.raises(RuntimeError):
        with store.hold_job("j1", op="cancel"):
            raise RuntimeError("worktree removal failed")
    assert store.get_active_slot("j1") is None

    # Mutations hold the claim for the whole operation: the save happens while the job is still claimed.
    store.create_job({
        "job_id": "j1",
        "state": "awaiting_review",
        "cwd": str(repo),
        "role": "worker",
        "backend": "fake",
        "model": "fake-worker",
        "effort": "high",
    })
    seen: dict = {}
    real_save = store.save_job

    def spy_save(job_data):
        seen["slot"] = store.get_active_slot("j1")
        real_save(job_data)

    monkeypatch.setattr(store, "save_job", spy_save)
    cancel_job(store, job_id="j1")
    assert seen["slot"] is not None and seen["slot"]["role"] == "admin"
    assert store.get_active_slot("j1") is None
