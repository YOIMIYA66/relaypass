"""Tests for atomic JobStore persistence, stale lock eviction, and bounded parallelism slots."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

import relaypass.store as store_mod
from relaypass.core import RelayError
from relaypass.process import _try_evict_stale, file_lock, pid_alive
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


def test_default_state_dir_env_checkout_then_user_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.delenv("RELAYPASS_STATE_DIR", raising=False)

    # Non-editable install (no pyproject.toml next to the package): never use site-packages/state.
    site_pkg = tmp_path / "site-packages" / "relaypass"
    site_pkg.mkdir(parents=True)
    monkeypatch.setattr(store_mod, "__file__", str(site_pkg / "store.py"))
    assert store_mod.default_state_dir() == fake_home / ".config" / "relaypass" / "state"

    # Source checkout keeps the repo-local state dir.
    checkout = tmp_path / "checkout"
    (checkout / "relaypass").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text("[project]\nname = 'relaypass'\n", encoding="utf-8")
    monkeypatch.setattr(store_mod, "__file__", str(checkout / "relaypass" / "store.py"))
    assert store_mod.default_state_dir() == checkout / "state"

    # Env var always wins.
    monkeypatch.setenv("RELAYPASS_STATE_DIR", str(tmp_path / "env-state"))
    assert store_mod.default_state_dir() == (tmp_path / "env-state").resolve()


def test_file_lock_unlock_never_clobbers_a_lock_reacquired_by_another_waiter(tmp_path: Path):
    lock = tmp_path / "race.lock"
    with file_lock(lock, timeout=2.0):
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
        # Simulate a late cleanup: our lock was evicted as stale and a newcomer acquired a fresh one.
        newcomer = {"pid": os.getpid(), "created": time.time(), "token": "newcomer-token"}
        lock.write_text(json.dumps(newcomer), encoding="utf-8")
    assert lock.is_file()
    assert json.loads(lock.read_text(encoding="utf-8"))["token"] == "newcomer-token"
    lock.unlink()


def test_try_evict_stale_claims_atomically_and_spares_fresh_locks(tmp_path: Path):
    lock = tmp_path / "evict.lock"
    fresh = {"pid": os.getpid(), "created": time.time(), "token": "fresh"}
    lock.write_text(json.dumps(fresh), encoding="utf-8")
    assert _try_evict_stale(lock, 300.0) is False
    assert json.loads(lock.read_text(encoding="utf-8"))["token"] == "fresh"

    stale = {"pid": 999_999_991, "created": 1.0, "token": "stale"}
    lock.write_text(json.dumps(stale), encoding="utf-8")
    assert _try_evict_stale(lock, 300.0) is True
    assert not lock.exists()
    assert list(tmp_path.glob("evict.lock.stale.*")) == []

    # A vanished lock is reported as evicted so the acquirer can retry immediately.
    assert _try_evict_stale(lock, 300.0) is True


def test_file_lock_thread_race_mutual_exclusion_and_stale_contention(tmp_path: Path):
    import threading

    lock = tmp_path / "mt.lock"
    # Everyone starts by contending on the same stale lock (competing evictors).
    lock.write_text(json.dumps({"pid": 999_999_991, "created": 1.0, "token": "stale"}), encoding="utf-8")

    counter_lock = threading.Lock()
    state = {"holders": 0, "max": 0, "acquires": 0}
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            for _ in range(15):
                with file_lock(lock, timeout=10.0):
                    with counter_lock:
                        state["holders"] += 1
                        state["max"] = max(state["max"], state["holders"])
                        state["acquires"] += 1
                    # The visible lockfile must always describe the current holder.
                    info = json.loads(lock.read_text(encoding="utf-8"))
                    assert info["pid"] == os.getpid()
                    time.sleep(0.002)
                    with counter_lock:
                        state["holders"] -= 1
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert state["acquires"] == 6 * 15
    assert state["max"] == 1  # strict mutual exclusion: never two holders at once
    assert not lock.exists()  # no late releaser left a fresh lock deleted-or-dangling
    assert list(tmp_path.glob("mt.lock.stale.*")) == []


def test_cwd_key_preserves_case_on_linux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(sys, "platform", "linux")
    mixed_case = tmp_path / "RepoWithCase"
    mixed_case.mkdir()

    key = store_mod._cwd_key(mixed_case)
    assert key == str(mixed_case.resolve())
    assert "RepoWithCase" in key
    assert key != key.casefold()


def test_peer_worker_allow_globs_scoped_to_live_workers_on_same_cwd(tmp_path: Path):
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    store = JobStore(tmp_path / "state", max_concurrent=4)
    store.acquire_slot("w1", cwd=repo_a, role="worker", allow_globs=["src/a.py"])
    store.acquire_slot("w2", cwd=repo_a, role="worker", allow_globs=["src/b.py"])
    store.acquire_slot("w3", cwd=repo_b, role="worker", allow_globs=["src/c.py"])
    store.acquire_slot("r1", cwd=repo_a, role="readonly", allow_globs=[])

    assert store.peer_worker_allow_globs("w1", cwd=repo_a) == ["src/b.py"]
    assert store.peer_worker_allow_globs("w3", cwd=repo_b) == []
    assert sorted(store.peer_worker_allow_globs("r1", cwd=repo_a)) == ["src/a.py", "src/b.py"]

    # Dead peer slots are excluded automatically.
    active = json.loads(store.active_path.read_text(encoding="utf-8"))
    active["ghost"] = {
        "pid": 999_999_991,
        "cwd_key": str(repo_a.resolve()).casefold(),
        "role": "worker",
        "allow_globs": ["src/ghost.py"],
    }
    store.active_path.write_text(json.dumps(active), encoding="utf-8")
    assert store.peer_worker_allow_globs("w1", cwd=repo_a) == ["src/b.py"]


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


def test_corrupt_active_json_and_failed_atomic_write_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from relaypass import store as store_mod

    store = JobStore(tmp_path / "state")
    store.active_path.write_text('["not-a-dict"]\n', encoding="utf-8")
    assert store.active_slots() == {}

    store.active_path.write_text('{"bad": "entry"}\n', encoding="utf-8")
    assert store.active_slots() == {}

    target = tmp_path / "state" / "fail.json"
    monkeypatch.setattr(store_mod.os, "replace", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        store_mod._atomic_write_json(target, {"ok": True})
    assert not list(target.parent.glob("fail.json.*.tmp"))
