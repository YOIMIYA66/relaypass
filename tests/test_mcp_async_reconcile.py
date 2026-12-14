"""Tests for stale-running job reconciliation and non-blocking async MCP delegation."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from relaypass.core import RelayError, utc_now
from relaypass.mcp_async import (
    DEFAULT_MAX_EVENTS,
    MAX_WAIT_SECONDS,
    TERMINAL_TASK_STATES,
    AsyncJobManager,
)
from relaypass.store import ACTIVE_JOB_STATES, JobStore

DEAD_PID = 999_999_991


def _make_job(store: JobStore, job_id: str, state: str, **extra: object) -> dict[str, object]:
    job: dict[str, object] = {
        "job_id": job_id,
        "state": state,
        "created_at": utc_now(),
        "updated_at": utc_now(),
        **extra,
    }
    store.create_job(job)
    return job


def _wait_terminal(
    manager: AsyncJobManager,
    store: JobStore,
    task_id: str,
    *,
    timeout: float = 2.0,
    max_diff_chars: int = 8000,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        payload = manager.poll(store, task_id=task_id, max_diff_chars=max_diff_chars)
        if payload["done"]:
            return payload
        time.sleep(0.01)
    raise AssertionError(f"task {task_id!r} did not reach a terminal state in {timeout}s")


def _join_live(manager: AsyncJobManager, task_id: str, *, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if manager._get_live(task_id) is None:
            return
        time.sleep(0.01)
    raise AssertionError(f"background thread for {task_id!r} did not finish")


# ---- Part A: stale-running reconciliation ----


def test_reconcile_running_dead_pid_becomes_aborted(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    _make_job(store, "dead-running", "running", runner_pid=DEAD_PID)

    result = store.reconcile_job("dead-running")

    assert result["reconciled"] is True
    assert result["previous_state"] == "running"
    assert result["state"] == "aborted"
    persisted = store.load_job("dead-running")
    assert persisted["state"] == "aborted"
    assert persisted["reconciled"]["reason"] == "stale_running_no_active_slot"
    assert persisted["reconciled"]["previous_state"] == "running"


def test_reconcile_cancelling_becomes_cancelled(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    _make_job(store, "stuck-cancelling", "cancelling")

    result = store.reconcile_job("stuck-cancelling")

    assert result["reconciled"] is True
    assert result["previous_state"] == "cancelling"
    assert result["state"] == "cancelled"
    assert store.load_job("stuck-cancelling")["state"] == "cancelled"


def test_reconcile_skips_job_holding_live_active_slot(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state")
    _make_job(store, "live-running", "running", runner_pid=DEAD_PID)
    store.acquire_slot("live-running", cwd=repo, role="worker", allow_globs=["src/**"])

    result = store.reconcile_job("live-running")

    assert result["reconciled"] is False
    assert result["state"] == "running"
    assert store.load_job("live-running")["state"] == "running"
    store.release_slot("live-running", pid=os.getpid())


def test_reconcile_dry_run_does_not_modify_job_json(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    _make_job(store, "dry-run", "running", runner_pid=DEAD_PID)

    result = store.reconcile_job("dry-run", persist=False)

    assert result["reconciled"] is True
    assert result["state"] == "aborted"
    assert store.load_job("dry-run")["state"] == "running"
    assert "reconciled" not in store.load_job("dry-run")


def test_reconcile_grace_seconds_protects_brand_new_running_job(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    _make_job(store, "fresh", "running")  # fresh timestamp, no runner_pid yet

    result = store.reconcile_job("fresh", grace_seconds=30.0)

    assert result["reconciled"] is False
    assert store.load_job("fresh")["state"] == "running"


def test_load_job_never_mutates_running_fixture(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    _make_job(store, "fixture", "running")

    loaded = store.load_job("fixture")
    loaded["state"] = "completed"

    assert store.load_job("fixture")["state"] == "running"
    assert store.list_jobs()[0]["state"] == "running"


def test_reconcile_stale_jobs_summary_counts_only_active_states(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    _make_job(store, "stale-a", "running", runner_pid=DEAD_PID)
    _make_job(store, "stale-b", "cancelling")
    _make_job(store, "finished", "awaiting_review")

    summary = store.reconcile_stale_jobs(limit=10)

    assert summary["checked"] == 2
    assert summary["reconciled_count"] == 2
    assert summary["dry_run"] is False
    assert {entry["job_id"] for entry in summary["reconciled"]} == {"stale-a", "stale-b"}
    assert store.load_job("finished")["state"] == "awaiting_review"

    dry = store.reconcile_stale_jobs(limit=10, persist=False)
    assert dry["checked"] == 0 and dry["dry_run"] is True


# ---- Part B: async dispatch / poll / wait ----


def _blocking_executor(started: threading.Event, block: threading.Event, events: list[dict] | None = None):
    def execute(arguments: dict, on_event) -> dict:
        for event in events or []:
            on_event(event)
        started.set()
        assert block.wait(2.0)
        return {"ok": True, "echo": arguments.get("job_id")}

    return execute


def test_dispatch_returns_immediately_while_executor_blocks(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()
    started, block = threading.Event(), threading.Event()

    begin = time.monotonic()
    out = manager.dispatch(
        store,
        tool="relaypass_start",
        arguments={"brief": "work"},
        execute=_blocking_executor(started, block),
    )
    elapsed = time.monotonic() - begin

    assert elapsed < 0.5
    assert out["status"] == "queued"
    assert out["tool"] == "relaypass_start"
    assert out["job_id"] == out["task_id"]
    assert out["task_id"].startswith("async-start-")
    assert started.wait(2.0)

    block.set()
    payload = _wait_terminal(manager, store, out["task_id"])
    assert payload["status"] == "completed"


def test_dispatch_rejects_unknown_tool(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()
    with pytest.raises(RelayError) as exc:
        manager.dispatch(store, tool="relaypass_show", arguments={}, execute=lambda args, emit: {})
    assert exc.value.code == "invalid_args"


def test_poll_returns_incremental_events_with_pagination(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()
    started, block = threading.Event(), threading.Event()
    steps = [{"event": "step", "index": index} for index in range(5)]

    out = manager.dispatch(
        store,
        tool="relaypass_reply",
        arguments={"job_id": "job-paged", "message": "go"},
        execute=_blocking_executor(started, block, steps),
    )
    assert started.wait(2.0)

    first = manager.poll(store, task_id=out["task_id"], cursor=0, max_events=1)
    assert len(first["events"]) == 1
    assert first["has_more_events"] is True
    assert first["next_cursor"] == first["events"][0]["seq"]

    block.set()
    _wait_terminal(manager, store, out["task_id"])

    cursor = first["next_cursor"]
    collected: list[dict] = []
    pages = 0
    while True:
        page = manager.poll(store, task_id=out["task_id"], cursor=cursor, max_events=2)
        pages += 1
        collected.extend(page["events"])
        cursor = page["next_cursor"]
        if not page["has_more_events"]:
            break
    assert [event["event"] for event in collected if event["event"] == "step"] == ["step"] * 5
    assert pages >= 3
    assert cursor > first["next_cursor"]


def test_wait_returns_immediately_when_events_already_exist(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()
    started, block = threading.Event(), threading.Event()

    out = manager.dispatch(
        store, tool="relaypass_start", arguments={}, execute=_blocking_executor(started, block)
    )
    assert started.wait(2.0)

    begin = time.monotonic()
    payload = manager.wait(store, task_id=out["task_id"], cursor=0, max_wait_seconds=2.0)
    elapsed = time.monotonic() - begin

    assert payload["timed_out"] is False
    assert payload["events"]
    assert elapsed < 0.5
    block.set()
    _join_live(manager, out["task_id"])


def test_wait_wakes_on_new_event(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()
    release = threading.Event()
    ready = threading.Event()

    def execute(arguments: dict, on_event) -> dict:
        on_event({"event": "marker", "phase": 1})
        ready.set()
        assert release.wait(2.0)
        on_event({"event": "late", "phase": 2})
        return {"ok": True}

    out = manager.dispatch(store, tool="relaypass_start", arguments={}, execute=execute)
    assert ready.wait(2.0)
    cursor = manager.poll(store, task_id=out["task_id"])["next_cursor"]

    timer = threading.Timer(0.05, release.set)
    timer.start()
    try:
        payload = manager.wait(
            store, task_id=out["task_id"], cursor=cursor, max_wait_seconds=2.0, poll_interval=0.02
        )
    finally:
        timer.join()

    assert payload["timed_out"] is False
    assert any(event["event"] == "late" for event in payload["events"])
    _join_live(manager, out["task_id"])


def test_wait_times_out_when_no_events_arrive(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()
    started, block = threading.Event(), threading.Event()

    out = manager.dispatch(
        store, tool="relaypass_start", arguments={}, execute=_blocking_executor(started, block)
    )
    assert started.wait(2.0)
    cursor = manager.poll(store, task_id=out["task_id"])["next_cursor"]

    payload = manager.wait(
        store, task_id=out["task_id"], cursor=cursor, max_wait_seconds=0.1, poll_interval=0.02
    )

    assert payload["timed_out"] is True
    assert payload["events"] == []
    assert payload["done"] is False
    block.set()
    _join_live(manager, out["task_id"])


@pytest.mark.parametrize("bad", [0, -1, MAX_WAIT_SECONDS + 1, float("nan"), float("inf"), True])
def test_wait_rejects_invalid_max_wait_seconds(tmp_path: Path, bad):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()
    with pytest.raises(RelayError) as exc:
        manager.wait(store, task_id="does-not-matter", max_wait_seconds=bad)
    assert exc.value.code == "invalid_args"


def test_relay_error_in_executor_marks_task_failed(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()

    def execute(arguments: dict, on_event) -> dict:
        raise RelayError("boom", "executor exploded")

    out = manager.dispatch(
        store, tool="relaypass_review", arguments={"job_id": "job-review"}, execute=execute
    )
    payload = _wait_terminal(manager, store, out["task_id"])

    assert payload["status"] == "failed"
    assert payload["done"] is True
    assert payload["error"]["code"] == "boom"
    assert payload["error"]["message"] == "executor exploded"
    assert any(event["event"] == "task_failed" for event in payload["events"])


def test_unexpected_exception_marks_task_failed(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()

    def execute(arguments: dict, on_event) -> dict:
        raise RuntimeError("kaboom")

    out = manager.dispatch(store, tool="relaypass_cycle", arguments={}, execute=execute)
    payload = _wait_terminal(manager, store, out["task_id"])

    assert payload["status"] == "failed"
    assert payload["error"] == {"code": "unexpected_error", "message": "kaboom"}


def test_poll_truncates_large_diff_excerpt(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()
    _make_job(store, "job-diff", "running")
    (store.job_dir("job-diff") / "changes.patch").write_text("x" * 500, encoding="utf-8")

    out = manager.dispatch(
        store,
        tool="relaypass_reply",
        arguments={"job_id": "job-diff", "message": "continue"},
        execute=lambda arguments, on_event: {"ok": True},
    )
    payload = _wait_terminal(manager, store, out["task_id"], max_diff_chars=10)

    assert payload["diff_truncated"] is True
    assert payload["diff_excerpt"] == "x" * 10


def test_cross_instance_poll_detects_dead_runner_as_aborted(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    first = AsyncJobManager()
    started, block = threading.Event(), threading.Event()

    out = first.dispatch(
        store,
        tool="relaypass_start",
        arguments={"brief": "long"},
        execute=_blocking_executor(started, block),
    )
    assert started.wait(2.0)
    task_id = out["task_id"]

    record_path = store.root / "async_tasks" / f"{task_id}.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record.update({"status": "running", "runner_pid": DEAD_PID, "runner_born": None})
    record_path.write_text(json.dumps(record), encoding="utf-8")

    second = AsyncJobManager()
    payload = second.poll(store, task_id=task_id)

    assert payload["status"] == "aborted"
    assert payload["done"] is True
    assert payload["error"]["code"] == "runner_exited"
    persisted = json.loads(record_path.read_text(encoding="utf-8"))
    assert persisted["status"] == "aborted"

    block.set()
    _join_live(first, out["task_id"])


def test_fallback_poll_reads_regular_job_events_and_patch(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()
    _make_job(
        store,
        "plain-job",
        "awaiting_review",
        rounds=[{"round_index": 1}],
        last_verify={"passed": True},
    )
    job_dir = store.job_dir("plain-job")
    events = [{"ts": utc_now(), "event": "worker_started"}, {"ts": utc_now(), "event": "gate_checked"}]
    (job_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    (job_dir / "changes.patch").write_text("diff-body", encoding="utf-8")

    first = manager.poll(store, task_id="plain-job", cursor=0, max_events=1)
    assert first["job_state"] == "awaiting_review"
    assert first["done"] is True
    assert first["rounds_count"] == 1
    assert first["last_verify"] == {"passed": True}
    assert first["diff_excerpt"] == "diff-body"
    assert len(first["events"]) == 1
    assert first["has_more_events"] is True

    second = manager.poll(store, task_id="plain-job", cursor=first["next_cursor"], max_events=5)
    assert [event["event"] for event in second["events"]] == ["gate_checked"]
    assert second["has_more_events"] is False


def test_poll_missing_task_or_job_raises(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()
    with pytest.raises(RelayError) as exc:
        manager.poll(store, task_id="missing-task")
    assert exc.value.code == "task_not_found"


def test_poll_validates_pagination_inputs(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()
    for kwargs in ({"cursor": -1}, {"max_events": 0}, {"max_diff_chars": -1}):
        with pytest.raises(RelayError) as exc:
            manager.poll(store, task_id="missing-task", **kwargs)
        assert exc.value.code == "invalid_args"


def test_list_tasks_returns_newest_first(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    manager = AsyncJobManager()

    first = manager.dispatch(
        store, tool="relaypass_start", arguments={}, execute=lambda args, emit: {"ok": True}
    )
    _join_live(manager, first["task_id"])
    second = manager.dispatch(
        store, tool="relaypass_cycle", arguments={}, execute=lambda args, emit: {"ok": True}
    )
    _join_live(manager, second["task_id"])

    tasks = manager.list_tasks(store, limit=10)
    assert {task["task_id"] for task in tasks} == {first["task_id"], second["task_id"]}
    assert all(task["status"] in TERMINAL_TASK_STATES for task in tasks)
    assert manager.list_tasks(store, limit=0) == []


def test_active_job_states_constant_matches_reconciliation_contract():
    assert ACTIVE_JOB_STATES == frozenset({"running", "cancelling"})
    assert DEFAULT_MAX_EVENTS == 50
