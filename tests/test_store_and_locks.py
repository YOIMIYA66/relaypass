"""Tests for atomic JobStore persistence, stale lock eviction, and bounded parallelism slots."""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

import relaypass.process as process_mod
import relaypass.runner as runner_mod
import relaypass.store as store_mod
from relaypass.core import RelayError
from relaypass.process import _try_evict_stale, active_cancel_file, cancel_file_scope, file_lock, pid_alive, run_cli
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


def test_file_lock_evicts_reused_pid_with_mismatched_born_even_when_stale_after_inf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import math
    from relaypass import process as process_mod

    lock = tmp_path / "supervisor.lock"
    monkeypatch.setattr(process_mod, "get_process_born", lambda pid: 1000 if pid == os.getpid() else 2000)
    monkeypatch.setattr(process_mod, "pid_alive", lambda pid: True)

    with file_lock(lock, timeout=1.0, stale_after=math.inf):
        meta = json.loads(lock.read_text(encoding="utf-8"))
        assert meta["pid"] == os.getpid()
        assert meta["born"] == 1000

    # Same live PID, matching born -> must NOT be evicted even with stale_after=inf.
    lock.write_text(json.dumps({"pid": 1692, "created": time.time(), "token": "t1", "born": 2000}), encoding="utf-8")
    assert _try_evict_stale(lock, math.inf) is False
    assert lock.exists()

    # Same live PID reused by a newer process (different born) -> evicted.
    lock.write_text(json.dumps({"pid": 1692, "created": time.time(), "token": "t2", "born": 1500}), encoding="utf-8")
    assert _try_evict_stale(lock, math.inf) is True
    assert not lock.exists()

    # Unknown born time (Windows ACL / transient /proc failure) must NOT evict a live lock.
    monkeypatch.setattr(process_mod, "get_process_born", lambda _pid: None)
    lock.write_text(json.dumps({"pid": 1692, "created": time.time(), "token": "t3", "born": 1500}), encoding="utf-8")
    assert _try_evict_stale(lock, math.inf) is False
    assert lock.exists()

    # Legacy lock without born stays protected while PID is alive and within stale_after.
    lock.write_text(json.dumps({"pid": 1692, "created": time.time(), "token": "t4"}), encoding="utf-8")
    assert _try_evict_stale(lock, math.inf) is False
    lock.unlink()


@pytest.mark.parametrize(("current_born", "expected_evicted"), [(101, False), (None, False), (102, True)])
def test_try_evict_stale_live_lock_born_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current_born: int | None, expected_evicted: bool
) -> None:
    lock = tmp_path / "live.lock"
    monkeypatch.setattr(process_mod, "pid_alive", lambda _pid: True)
    monkeypatch.setattr(process_mod, "get_process_born", lambda _pid: current_born)
    lock.write_text(json.dumps({"pid": 4242, "created": time.time(), "token": "live", "born": 101}), encoding="utf-8")
    assert _try_evict_stale(lock, 300.0) is expected_evicted
    assert lock.exists() is (not expected_evicted)


def test_try_evict_stale_infinite_timeout_lock_survives_unknown_born(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = tmp_path / "supervisor.lock"
    monkeypatch.setattr(process_mod, "pid_alive", lambda _pid: True)
    monkeypatch.setattr(process_mod, "get_process_born", lambda _pid: None)
    lock.write_text(json.dumps({"pid": 4242, "created": time.time(), "token": "tunnel", "born": 101}), encoding="utf-8")
    assert _try_evict_stale(lock, float("inf")) is False
    assert json.loads(lock.read_text(encoding="utf-8"))["token"] == "tunnel"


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


def test_slot_pid_reuse_born_mismatch_and_optional_ttl_are_evicted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state")
    monkeypatch.setattr(store_mod, "get_process_born", lambda pid: 100)
    store.acquire_slot("reused", cwd=repo, role="worker", allow_globs=[])
    assert store.get_active_slot("reused")["born"] == 100

    monkeypatch.setattr(store_mod, "get_process_born", lambda pid: 200)
    assert store.get_active_slot("reused") is None
    assert store.active_slots() == {}

    store.acquire_slot("expired", cwd=repo, role="worker", allow_globs=[], stale_after=-1)
    assert store.get_active_slot("expired") is None


def test_list_jobs_retries_transient_sharing_violation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = JobStore(tmp_path / "state")
    store.create_job({"job_id": "job-1", "state": "running"})
    original = Path.read_text
    attempts = 0

    def flaky_read(path: Path, *args, **kwargs):
        nonlocal attempts
        if path == store.job_file("job-1") and attempts < 2:
            attempts += 1
            raise PermissionError("transient sharing violation")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read)
    assert [job["job_id"] for job in store.list_jobs()] == ["job-1"]
    assert attempts == 2


@pytest.mark.parametrize("use_context", [False, True])
def test_run_cli_cooperative_cancel_file_and_contextvar(tmp_path: Path, use_context: bool):
    marker = tmp_path / ".cancel"
    timer = threading.Timer(0.2, lambda: marker.write_text("stop\n", encoding="utf-8"))
    timer.start()
    try:
        if use_context:
            with cancel_file_scope(marker):
                output = run_cli(
                    [sys.executable, "-c", "import time; time.sleep(30)"], cwd=tmp_path, timeout=10
                )
        else:
            output = run_cli(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=tmp_path,
                timeout=10,
                cancel_file=marker,
            )
    finally:
        timer.join()
    assert output.canceled is True
    assert output.timed_out is False
    assert output.duration_ms < 10_000


def test_run_cli_stdin_survives_multiple_poll_slices(tmp_path: Path):
    code = "import sys,time; print(sys.stdin.read().upper(), end='', flush=True); time.sleep(0.5)"
    output = run_cli([sys.executable, "-c", code], cwd=tmp_path, stdin_text="hello", timeout=10)
    assert output.stdout == "HELLO"
    assert output.timed_out is False and output.canceled is False
    assert output.exit_code == 0


def test_run_cli_cancel_poll_writes_large_stdin_completely(tmp_path: Path):
    payload = "x" * (256 * 1024 + 17)
    code = "import sys; print(len(sys.stdin.buffer.read()))"
    output = run_cli(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        stdin_text=payload,
        timeout=10,
        cancel_file=tmp_path / ".cancel",
    )
    assert output.stdout.strip() == str(len(payload.encode("utf-8")))
    assert output.timed_out is False and output.canceled is False
    assert output.exit_code == 0


def test_run_cli_windows_timeout_terminates_job_and_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    events = []

    class FakeJob:
        def assign(self, pid):
            return True

        def terminate(self):
            events.append("job")

        def close(self):
            events.append("close")

    class FakeProcess:
        pid = 1234
        returncode = -1
        stdout = io.BytesIO()
        stderr = io.BytesIO()
        stdin = None

    proc = FakeProcess()
    monkeypatch.setattr(process_mod.os, "name", "nt")
    monkeypatch.setattr(process_mod.subprocess, "Popen", lambda *args, **kwargs: proc)
    monkeypatch.setattr(process_mod, "_WinJobObject", lambda: FakeJob())
    monkeypatch.setattr(process_mod, "terminate_tree", lambda child: events.append(child))
    output = process_mod.run_cli(["child"], cwd=tmp_path, timeout=0, cancel_file=tmp_path / ".cancel")
    assert output.timed_out is True
    assert events == ["job", proc, "close"]


def test_cancel_request_during_round_ends_in_cancelled_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state")
    real = runner_mod.get_adapter("fake")

    class CancelRequestedAdapter:
        name = real.name

        def resolve_model(self, *args, **kwargs):
            return real.resolve_model(*args, **kwargs)

        def run_round(self, **kwargs):
            # Simulates cancel_job() from another process while the backend is still running.
            active_cancel_file().write_text("stop\n", encoding="utf-8")
            return real.run_round(**kwargs)

    monkeypatch.setattr(runner_mod, "get_adapter", lambda name: CancelRequestedAdapter())
    payload = runner_mod.start_job(
        store, cwd=repo, brief="do work", backend="fake", allow_globs=[], allow_non_git=True, quiet=True
    )

    assert payload["state"] == "cancelled"
    assert payload["cancellation"]["cancelled_at"]
    assert not store.cancel_marker_path(payload["job_id"]).exists()
    assert store.active_slots() == {}


@pytest.mark.parametrize("arrival", ["before_final_check", "after_final_check"])
def test_cancel_arriving_after_round_marker_check_is_not_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arrival: str
):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state")
    original_save, original_compact = runner_mod._save_round_job, runner_mod._compact_payload
    requested: list[dict] = []
    latched = False

    def save_round(store_arg, job_data):
        nonlocal latched
        original_save(store_arg, job_data)
        if arrival == "before_final_check" and job_data.get("rounds") and not latched:
            latched = True
            requested.append(cancel_job(store, job_id=job_data["job_id"], reason="late"))

    def compact(job, **kwargs):
        nonlocal latched
        # The finalizer and cancel_job pass extra=; only the plain success-path call is hooked.
        if arrival == "after_final_check" and not kwargs and not latched:
            latched = True
            requested.append(cancel_job(store, job_id=job["job_id"], reason="late"))
        return original_compact(job, **kwargs)

    monkeypatch.setattr(runner_mod, "_save_round_job", save_round)
    monkeypatch.setattr(runner_mod, "_compact_payload", compact)
    payload = runner_mod.start_job(
        store, cwd=repo, brief="do work", backend="fake", allow_globs=[], allow_non_git=True, quiet=True
    )

    assert requested[0]["state"] == "cancelling"
    assert store.load_job(payload["job_id"])["state"] == "cancelled"
    assert not store.cancel_marker_path(payload["job_id"]).exists()
    assert store.active_slots() == {}
    if arrival == "before_final_check":
        assert payload["state"] == "cancelled"


def test_cancel_keep_worktree_survives_round_end_save(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    worktree = tmp_path / "state" / "worktrees" / "keep-wt"
    store = JobStore(tmp_path / "state")
    requested = []
    removed = []
    real_sync = runner_mod._sync_worktree_patch

    def fake_create_worktree(source_cwd, wt_path):
        wt_path.mkdir(parents=True)
        return {"worktree_path": str(wt_path)}

    def sync_after_cancel(store_arg, job, exec_cwd):
        if not requested:
            requested.append(cancel_job(store, job_id=job["job_id"], reason="keep it", keep_worktree=True))
            with pytest.raises(RelayError) as exc:
                runner_mod.start_job(store, cwd=repo, brief="retry", backend="fake", job_id="keep-wt", quiet=True)
            assert exc.value.code == "job_exists"
            assert store.cancel_marker_path("keep-wt").is_file()
        return real_sync(store_arg, job, exec_cwd)

    monkeypatch.setattr(runner_mod, "create_worktree", fake_create_worktree)
    monkeypatch.setattr(runner_mod, "remove_worktree", lambda *args: removed.append(args) or True)
    monkeypatch.setattr(runner_mod, "_sync_worktree_patch", sync_after_cancel)
    payload = runner_mod.start_job(
        store,
        cwd=repo,
        brief="do work",
        backend="fake",
        job_id="keep-wt",
        allow_globs=[],
        allow_non_git=True,
        use_worktree=True,
        quiet=True,
    )

    assert requested[0]["state"] == "cancelling"
    assert payload["state"] == "cancelled"
    assert payload["cancellation"]["worktree_removed"] is False
    assert payload["cancellation"]["reason"] == "keep it"
    assert payload["cancellation"]["requested_at"]
    assert worktree.is_dir()
    assert removed == []


def test_cancel_waits_for_round_save_and_preserves_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state")
    store.create_job({
        "job_id": "save-race", "state": "running", "cwd": str(repo), "role": "worker",
        "backend": "fake", "model": "fake-worker", "effort": "high",
    })
    store.acquire_slot("save-race", cwd=repo, role="worker", allow_globs=[])
    stale = store.load_job("save-race")
    stale["state"] = "awaiting_review"
    real_save = store.save_job
    save_started, cancel_started, release_save = threading.Event(), threading.Event(), threading.Event()
    errors = []

    def delayed_save(job_data):
        if job_data is stale:
            save_started.set()
            assert release_save.wait(2)
        return real_save(job_data)

    def run_save():
        try:
            runner_mod._save_round_job(store, stale)
        except BaseException as exc:
            errors.append(exc)

    def run_cancel():
        try:
            cancel_started.set()
            cancel_job(store, job_id="save-race", reason="stop", keep_worktree=True)
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(store, "save_job", delayed_save)
    save_thread = threading.Thread(target=run_save)
    cancel_thread = threading.Thread(target=run_cancel)
    save_thread.start()
    assert save_started.wait(2)
    cancel_thread.start()
    assert cancel_started.wait(2)
    time.sleep(0.05)
    release_save.set()
    save_thread.join(2)
    cancel_thread.join(2)

    assert not save_thread.is_alive() and not cancel_thread.is_alive()
    assert errors == []
    persisted = store.load_job("save-race")
    assert persisted["state"] == "cancelling"
    assert persisted["cancellation"]["keep_worktree"] is True
    assert persisted["cancellation"]["reason"] == "stop"
    store.release_slot("save-race", pid=os.getpid())


def test_cancel_releases_store_lock_during_worktree_removal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    worktree = tmp_path / "worktree"
    repo.mkdir()
    worktree.mkdir()
    store = JobStore(tmp_path / "state")
    store.create_job({
        "job_id": "slow-remove", "state": "cancelling", "cwd": str(worktree), "role": "worker",
        "backend": "fake", "model": "fake-worker", "effort": "high", "use_worktree": True,
        "source_cwd": str(repo), "worktree_path": str(worktree),
        "cancellation": {"status": "cancelling", "reason": "stop", "worktree_removed": False},
    })
    store.cancel_marker_path("slow-remove").write_text("stop\n", encoding="utf-8")
    acquired = []

    def remove_with_lock_probe(*args):
        with file_lock(store.lock_path, timeout=0.2):
            acquired.append(True)
        return True

    monkeypatch.setattr(runner_mod, "remove_worktree", remove_with_lock_probe)
    payload = runner_mod._finalize_cancel_if_requested(store, "slow-remove")
    assert acquired == [True]
    assert payload["state"] == "cancelled"
    assert payload["cancellation"]["worktree_removed"] is True
    assert not store.cancel_marker_path("slow-remove").exists()


def test_reply_and_review_reject_cancelling_job_without_removing_marker(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state")
    store.create_job({
        "job_id": "stopping",
        "state": "cancelling",
        "cwd": str(repo),
        "role": "worker",
        "backend": "fake",
        "model": "fake-worker",
        "effort": "high",
        "native_session_id": "session-1",
    })
    marker = store.cancel_marker_path("stopping")
    marker.write_text("stop\n", encoding="utf-8")

    for call in (
        lambda: runner_mod.reply_job(store, job_id="stopping", message="continue", quiet=True),
        lambda: runner_mod.review_job(store, job_id="stopping", quiet=True),
    ):
        with pytest.raises(RelayError) as exc:
            call()
        assert exc.value.code == "job_cancelling"
        assert marker.read_text(encoding="utf-8") == "stop\n"
        assert store.load_job("stopping")["state"] == "cancelling"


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
        lambda: revert_job(store, job_id="live-1"),
    ):
        with pytest.raises(RelayError) as exc:
            call()
        assert exc.value.code == "job_running"
        assert f"pid={os.getpid()}" in exc.value.message
        assert store.load_job("live-1")["state"] == "awaiting_review"
        assert set(store.active_slots()) == {"live-1"}

    cancelling = cancel_job(store, job_id="live-1", reason="stop now")
    assert cancelling["state"] == "cancelling"
    assert cancelling["cancellation"]["status"] == "cancelling"
    assert store.cancel_marker_path("live-1").read_text(encoding="utf-8") == "stop now\n"
    assert set(store.active_slots()) == {"live-1"}

    store.release_slot("live-1", pid=os.getpid())
    cancelled = cancel_job(store, job_id="live-1", reason="finish cleanup")
    assert cancelled["state"] == "cancelled"
    assert not store.cancel_marker_path("live-1").exists()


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


def test_active_slots_missing_file_returns_empty(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    assert not store.active_path.exists()
    assert store.active_slots() == {}


@pytest.mark.parametrize("payload", ["{not json", "[]", '"text"', "null"])
def test_corrupt_active_json_fails_closed_without_overwrite(tmp_path: Path, payload: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state")
    store.active_path.write_text(payload, encoding="utf-8")

    with pytest.raises(RelayError) as exc_read:
        store.active_slots()
    assert exc_read.value.code == "active_slots_corrupt"

    with pytest.raises(RelayError) as exc_acquire:
        store.acquire_slot("new-job", cwd=repo, role="worker", allow_globs=[])
    assert exc_acquire.value.code == "active_slots_corrupt"

    with pytest.raises(RelayError) as exc_release:
        store.release_slot("old-job")
    assert exc_release.value.code == "active_slots_corrupt"

    assert store.active_path.read_text(encoding="utf-8") == payload


@pytest.mark.parametrize(
    "payload",
    [
        {"jobA": None},
        {"jobA": {"pid": "not-an-int"}},
        {"jobA": {"pid": True}},
        {"jobA": {"pid": 0}},
        {"jobA": {"pid": 123, "allow_globs": "src/*.py"}},
        {"jobA": {"pid": 123, "expires_at": True}},
    ],
)
def test_corrupt_active_slot_entry_fails_closed_without_overwrite(tmp_path: Path, payload: dict) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state")
    raw = json.dumps(payload)
    store.active_path.write_text(raw, encoding="utf-8")

    with pytest.raises(RelayError) as exc_read:
        store.active_slots()
    assert exc_read.value.code == "active_slots_corrupt"

    with pytest.raises(RelayError) as exc_acquire:
        store.acquire_slot("new-job", cwd=repo, role="worker", allow_globs=[])
    assert exc_acquire.value.code == "active_slots_corrupt"

    assert store.active_path.read_text(encoding="utf-8") == raw


def test_unreadable_active_json_permission_error_fails_closed_without_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state")
    sentinel = json.dumps({
        "live": {"pid": os.getpid(), "role": "worker", "cwd_key": store_mod._cwd_key(repo), "allow_globs": []}
    })
    store.active_path.write_text(sentinel, encoding="utf-8")
    original_read_text = Path.read_text

    def deny_active(path: Path, *args, **kwargs):
        if path == store.active_path:
            raise PermissionError("access denied")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny_active)

    with pytest.raises(RelayError) as exc_read:
        store.active_slots()
    assert exc_read.value.code == "active_slots_unreadable"

    with pytest.raises(RelayError) as exc_acquire:
        store.acquire_slot("new-job", cwd=repo, role="worker", allow_globs=[])
    assert exc_acquire.value.code == "active_slots_unreadable"

    with pytest.raises(RelayError) as exc_release:
        store.release_slot("live")
    assert exc_release.value.code == "active_slots_unreadable"

    monkeypatch.setattr(Path, "read_text", original_read_text)
    assert store.active_path.read_text(encoding="utf-8") == sentinel


def test_corrupt_active_json_and_failed_atomic_write_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from relaypass import store as store_mod

    store = JobStore(tmp_path / "state")
    raw = '{"bad": "entry"}\n'
    store.active_path.write_text(raw, encoding="utf-8")
    with pytest.raises(RelayError) as exc:
        store.active_slots()
    assert exc.value.code == "active_slots_corrupt"
    assert store.active_path.read_text(encoding="utf-8") == raw

    target = tmp_path / "state" / "fail.json"
    monkeypatch.setattr(store_mod.os, "replace", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        store_mod._atomic_write_json(target, {"ok": True})
    assert not list(target.parent.glob("fail.json.*.tmp"))
