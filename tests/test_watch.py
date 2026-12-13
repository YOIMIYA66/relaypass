from __future__ import annotations

import io
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from relaypass.core import RelayError
from relaypass.events import save_flow_checkpoint
from relaypass.store import JobStore
from relaypass.watch import CLEAR_SCREEN, collect_watch_snapshot, render_watch_table, watch_loop


class _FakeTty(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def _tty_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")


def _sleep_spy() -> tuple[Callable[[float], None], list[float]]:
    calls: list[float] = []

    def sleep(seconds: float) -> None:
        calls.append(seconds)

    return sleep, calls


def _save_job(store: JobStore, job_id: str, updated_at: str, **fields: Any) -> None:
    job = {"job_id": job_id, "created_at": updated_at, "cwd": str(store.root), **fields}
    store.save_job(job)
    job["updated_at"] = updated_at
    store.job_file(job_id).write_text(json.dumps(job), encoding="utf-8")


def _save_flow(state: Path, flow_id: str, updated_at: str, gates: tuple[bool, ...] = (True,)) -> None:
    save_flow_checkpoint(
        state,
        {
            "flow_id": flow_id,
            "cwd": str(state.parent / "workspace"),
            "created_at": "2026-12-01T00:00:00+00:00",
            "updated_at": updated_at,
            "completed_stages": {f"stage-{index}": {"job_id": f"job-{index}"} for index in range(len(gates))},
            "trace": [{"stage": f"stage-{index}", "gate_passed": passed} for index, passed in enumerate(gates)],
        },
    )


def _populate(store: JobStore) -> None:
    store.acquire_slot("job-live", cwd=store.root, role="worker", allow_globs=[])
    _save_job(store, "job-live", "2026-12-13T10:00:02+00:00", state="running", backend="codex", role="worker")
    _save_job(
        store,
        "job-done",
        "2026-12-13T10:00:01+00:00",
        state="completed",
        backend="claude",
        model="m",
        role="worker",
        rounds=[{"index": 0}, {"index": 1}],
        touched_files=["a.py", "b.py"],
    )
    _save_flow(store.root, "flow-new", "2026-12-13T09:00:00+00:00", gates=(True, True))
    _save_flow(store.root, "flow-old", "2026-12-12T09:00:00+00:00", gates=(True, False))
    corrupt = store.root / "flows" / "flow-corrupt" / "flow.json"
    corrupt.parent.mkdir(parents=True)
    corrupt.write_text("{not-json", encoding="utf-8")


def _snapshot(**overrides: Any) -> dict[str, Any]:
    return {
        "timestamp": "2026-12-13T10:00:00+00:00",
        "state_dir": "/state",
        "max_concurrent": 4,
        "active_count": 1,
        "active_slots": [{"job_id": "job-live", "role": "worker", "pid": 4242, "started_at": "2026-12-13T09:59:00+00:00"}],
        "jobs": [
            {
                "job_id": "job-live",
                "state": "running",
                "backend": "codex",
                "model": None,
                "role": "worker",
                "updated_at": "2026-12-13T10:00:02+00:00",
                "rounds_count": 0,
                "touched_files_count": 0,
            },
            {
                "job_id": "job-done",
                "state": "completed",
                "backend": "a-very-long-backend-name",
                "model": "m",
                "role": "worker",
                "updated_at": "2026-12-13T10:00:01+00:00",
                "rounds_count": 2,
                "touched_files_count": 2,
            },
        ],
        "flows": [
            {
                "flow_id": "flow-new",
                "updated_at": "2026-12-13T09:00:00+00:00",
                "completed_stages": 2,
                "steps": 2,
                "all_gates_passed": True,
            }
        ],
        "flows_skipped": 0,
        **overrides,
    }


def _line(lines: list[str], prefix: str) -> str:
    return next(line for line in lines if line.startswith(prefix))


def _assert_cell_aligned(line: str, offset: int, value: str) -> None:
    assert line[offset:].startswith(value)
    assert len(line) == offset + len(value) or line[offset + len(value)] == " "


def test_collect_watch_snapshot_on_empty_store(tmp_path: Path) -> None:
    snapshot = collect_watch_snapshot(JobStore(tmp_path / "state"))

    assert snapshot["state_dir"] == str(tmp_path / "state")
    assert snapshot["max_concurrent"] == 4
    assert snapshot["active_count"] == 0
    assert snapshot["active_slots"] == []
    assert snapshot["jobs"] == []
    assert snapshot["flows"] == []
    assert snapshot["flows_skipped"] == 0
    assert snapshot["timestamp"]


def test_collect_watch_snapshot_on_populated_store(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    _populate(store)

    snapshot = collect_watch_snapshot(store)

    assert snapshot["active_count"] == 1
    slots = snapshot["active_slots"]
    assert len(slots) == 1
    assert slots[0]["job_id"] == "job-live"
    assert slots[0]["role"] == "worker"
    assert slots[0]["pid"] == os.getpid()
    assert slots[0]["started_at"]
    assert [job["job_id"] for job in snapshot["jobs"]] == ["job-live", "job-done"]
    done = snapshot["jobs"][1]
    assert done["state"] == "completed"
    assert done["backend"] == "claude"
    assert done["model"] == "m"
    assert done["role"] == "worker"
    assert done["updated_at"] == "2026-12-13T10:00:01+00:00"
    assert done["rounds_count"] == 2
    assert done["touched_files_count"] == 2
    assert [flow["flow_id"] for flow in snapshot["flows"]] == ["flow-new", "flow-old"]
    assert snapshot["flows_skipped"] == 1
    assert collect_watch_snapshot(store, limit=1, flow_limit=1)["jobs"][0]["job_id"] == "job-live"
    assert [flow["flow_id"] for flow in collect_watch_snapshot(store, flow_limit=1)["flows"]] == ["flow-new"]


def test_render_watch_table_plain_has_no_ansi_and_aligned_columns() -> None:
    out = render_watch_table(_snapshot())

    assert "\x1b[" not in out
    lines = out.splitlines()
    assert lines[0] == "relaypass watch  |  slots: 1/4  |  jobs: 2  |  flows: 1  |  2026-12-13T10:00:00+00:00"
    assert "ACTIVE SLOTS" in lines
    assert "job-live" in _line(lines, "job-live")
    slot_row = _line(lines, "job-live")
    assert "worker" in slot_row
    assert "4242" in slot_row
    jobs_header = lines[lines.index("RECENT JOBS") + 1]
    assert jobs_header.startswith("JOB ID")
    for title in ("STATE", "BACKEND", "ROLE", "FILES", "UPDATED"):
        assert title in jobs_header
    row = _line(lines, "job-done")
    _assert_cell_aligned(row, jobs_header.index("STATE"), "completed")
    _assert_cell_aligned(row, jobs_header.index("BACKEND"), "a-very-long-…")
    _assert_cell_aligned(row, jobs_header.index("ROLE"), "worker")
    _assert_cell_aligned(row, jobs_header.index("FILES"), "2")
    _assert_cell_aligned(row, jobs_header.index("UPDATED"), "2026-12-13T10:00:01+00:00")
    flows_header = lines[lines.index("RECENT FLOWS") + 1]
    flow_row = _line(lines, "flow-new")
    _assert_cell_aligned(flow_row, flows_header.index("COMPLETED"), "2")
    _assert_cell_aligned(flow_row, flows_header.index("STEPS"), "2")
    _assert_cell_aligned(flow_row, flows_header.index("GATES"), "pass")
    _assert_cell_aligned(flow_row, flows_header.index("UPDATED"), "2026-12-13T09:00:00+00:00")
    assert "RECENT FLOWS" in lines


def test_render_watch_table_without_slots_or_flows() -> None:
    out = render_watch_table(_snapshot(active_count=0, active_slots=[], flows=[]))

    assert "\x1b[" not in out
    assert "(no active slots)" in out
    assert "RECENT FLOWS" not in out
    assert out.splitlines()[0] == "relaypass watch  |  slots: 0/4  |  jobs: 2  |  flows: 0  |  2026-12-13T10:00:00+00:00"


def test_render_watch_table_color_applies_state_colors() -> None:
    jobs = [{"job_id": f"job-{state}", "state": state} for state in ("completed", "accepted", "running", "awaiting_review", "gate_failed")]
    jobs += [{"job_id": f"job-{state}", "state": state} for state in ("verify_failed", "error", "blocked", "budget_exceeded", "reverted")]
    out = render_watch_table(_snapshot(jobs=jobs), color=True)

    for state in ("completed", "accepted"):
        assert f"\x1b[32m{state}" in out
    assert "\x1b[36mrunning" in out
    assert "\x1b[33mawaiting_review" in out
    for state in ("gate_failed", "verify_failed", "error", "blocked", "budget_exceeded"):
        assert f"\x1b[31m{state}" in out
    assert "\x1b[31mreverted" not in out
    assert out.count("\x1b[0m") == 9
    assert "reverted" in out


def test_watch_loop_once_renders_single_frame_without_sleeping(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    _populate(store)
    sleep, calls = _sleep_spy()
    table = io.StringIO()

    rc = watch_loop(store, stream=table, once=True, sleep_fn=sleep)

    assert rc == 0
    assert calls == []
    assert table.getvalue().count("relaypass watch") == 1
    assert CLEAR_SCREEN not in table.getvalue()
    assert "\x1b[" not in table.getvalue()

    payload = io.StringIO()
    rc = watch_loop(store, stream=payload, once=True, fmt="json", sleep_fn=sleep)

    assert rc == 0
    assert calls == []
    lines = payload.getvalue().splitlines()
    assert len(lines) == 1
    snapshot = json.loads(lines[0])
    assert snapshot["active_count"] == 1
    assert [job["job_id"] for job in snapshot["jobs"]] == ["job-live", "job-done"]
    assert snapshot["flows"][0]["flow_id"] == "flow-new"


def test_watch_loop_max_ticks_redraws_and_sleeps_between_ticks(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    _populate(store)
    sleep, calls = _sleep_spy()
    out = _FakeTty()

    rc = watch_loop(store, stream=out, interval=0.5, max_ticks=3, sleep_fn=sleep)

    assert rc == 0
    assert calls == [0.5, 0.5]
    rendered = out.getvalue()
    assert rendered.count(CLEAR_SCREEN) == 3
    assert rendered.count("relaypass watch") == 3
    assert "\x1b[36mrunning" in rendered and "\x1b[32mcompleted" in rendered


def test_watch_loop_no_color_suppresses_ansi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = JobStore(tmp_path / "state")
    _populate(store)
    sleep, _calls = _sleep_spy()

    flagged = _FakeTty()
    assert watch_loop(store, stream=flagged, max_ticks=2, no_color=True, sleep_fn=sleep) == 0
    assert "\x1b[" not in flagged.getvalue()
    assert flagged.getvalue().count("relaypass watch") == 2

    env_guarded = _FakeTty()
    monkeypatch.setenv("NO_COLOR", "1")
    assert watch_loop(store, stream=env_guarded, max_ticks=2, sleep_fn=sleep) == 0
    assert "\x1b[" not in env_guarded.getvalue()


def test_watch_loop_json_mode_emits_ndjson_without_ansi(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    _populate(store)
    sleep, calls = _sleep_spy()
    out = _FakeTty()

    rc = watch_loop(store, stream=out, fmt="json", interval=2, max_ticks=3, sleep_fn=sleep)

    assert rc == 0
    assert calls == [2.0, 2.0]
    rendered = out.getvalue()
    assert "\x1b[" not in rendered
    lines = rendered.splitlines()
    assert len(lines) == 3
    snapshots = [json.loads(line) for line in lines]
    assert [len(snapshot["jobs"]) for snapshot in snapshots] == [2, 2, 2]
    assert snapshots[0]["timestamp"] <= snapshots[2]["timestamp"]


def test_watch_loop_keyboard_interrupt_returns_zero(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    _populate(store)

    def interrupt(_seconds: float) -> None:
        raise KeyboardInterrupt

    out = io.StringIO()
    rc = watch_loop(store, stream=out, sleep_fn=interrupt)

    assert rc == 0
    assert out.getvalue().count("relaypass watch") == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"fmt": "xml"},
        {"interval": 0},
        {"interval": -1.0},
        {"interval": float("inf")},
        {"interval": float("nan")},
        {"interval": True},
        {"limit": 0},
        {"limit": True},
        {"flow_limit": 0},
        {"max_ticks": 0},
        {"max_ticks": True},
    ],
    ids=str,
)
def test_watch_loop_rejects_invalid_args(tmp_path: Path, kwargs: dict[str, Any]) -> None:
    with pytest.raises(RelayError) as info:
        watch_loop(JobStore(tmp_path / "state"), **kwargs)
    assert info.value.code == "invalid_args"


@pytest.mark.parametrize("kwargs", [{"limit": 0}, {"limit": True}, {"flow_limit": 0}, {"flow_limit": True}])
def test_collect_watch_snapshot_rejects_invalid_args(tmp_path: Path, kwargs: dict[str, Any]) -> None:
    with pytest.raises(RelayError) as info:
        collect_watch_snapshot(JobStore(tmp_path / "state"), **kwargs)
    assert info.value.code == "invalid_args"
