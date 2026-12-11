"""Offline regressions for structured flow events and checkpoint resume."""

from __future__ import annotations

import concurrent.futures
import io
import json
from pathlib import Path
from typing import Any

import pytest

from relaypass import flow as flow_mod
from relaypass.core import RelayError
from relaypass.events import EventEmitter, should_use_ansi
from relaypass.flow import agent, flow


class _TTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def _payload(
    job_id: str, *, summary: str, state: str = "completed", gate_passed: bool = True
) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "state": state,
        "backend": "fake",
        "model": "fake-worker",
        "role": "readonly",
        "touched_files": [f"{job_id}.txt"],
        "last_round": {
            "kind": "run",
            "backend": "fake",
            "model": "fake-worker",
            "role": "readonly",
            "duration_ms": 5,
            "parsed": {"status": "DONE", "summary": summary},
            "gate": {"passed": gate_passed},
        },
    }


def _install_run_router(
    monkeypatch: pytest.MonkeyPatch, calls: list[str], outcomes: dict[str, dict[str, Any]]
) -> None:
    def start_job(*_args: Any, brief: str, job_id: str | None = None, **_kwargs: Any) -> dict[str, Any]:
        calls.append(brief)
        outcome = outcomes[brief]
        options = {key: value for key, value in outcome.items() if key != "summary"}
        return _payload(job_id or f"job-{len(calls)}", summary=outcome.get("summary", brief), **options)

    monkeypatch.setattr(flow_mod, "start_job", start_job)


def test_event_emitter_ndjson_callback_and_unicode() -> None:
    stream = io.StringIO()
    seen: list[dict[str, Any]] = []
    emitter = EventEmitter(stream=stream, on_event=seen.append)

    returned = emitter.emit("step_completed", stage="café", gate_passed=True)

    assert returned["event"] == "step_completed" and returned["ts"]
    assert seen == [returned]
    assert stream.getvalue().count("\n") == 1
    assert "café" in stream.getvalue() and ": " not in stream.getvalue()
    assert json.loads(stream.getvalue()) == returned


def test_event_emitter_thread_safety() -> None:
    stream = io.StringIO()
    seen: list[dict[str, Any]] = []
    emitter = EventEmitter(stream=stream, on_event=seen.append)

    def emit(index: int) -> None:
        emitter.emit("step_completed", index=index, stage=f"stage-{index}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(emit, range(80)))

    lines = stream.getvalue().splitlines()
    assert len(lines) == len(seen) == 80
    assert {json.loads(line)["index"] for line in lines} == set(range(80))


def test_should_use_ansi_environment_and_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    assert should_use_ansi(None) is False
    assert should_use_ansi(io.StringIO()) is False
    assert should_use_ansi(_TTY()) is True

    monkeypatch.setenv("NO_COLOR", "1")
    assert should_use_ansi(_TTY()) is False
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("TERM", "dumb")
    assert should_use_ansi(_TTY()) is False


def test_event_emitter_ansi_progress_and_terminal_newlines(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    stream = _TTY()
    emitter = EventEmitter(stream=stream, ansi_progress=True)

    emitter.emit("step_started", stage="build")
    emitter.emit("flow_completed", flow_id="flow-test")

    assert stream.getvalue() == (
        "\r\x1b[2K[relaypass] step_started build"
        "\r\x1b[2K[relaypass] flow_completed\n"
    )


def test_checkpoint_written_atomically_and_flow_id_validated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _install_run_router(monkeypatch, calls, {"inspect": {}})
    state = tmp_path / "state"

    with flow(tmp_path, state_dir=state, flow_id="saved-flow", persist=True) as ctx:
        result = ctx.run(agent("fake", role="readonly"), "inspect", stage="inspect")
        assert result.ok and ctx.persist
        checkpoint_path = state / "flows" / "saved-flow" / "flow.json"
        checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        assert checkpoint["flow_id"] == "saved-flow"
        assert checkpoint["created_at"] and checkpoint["updated_at"]
        assert checkpoint["resumed_from"] is None
        assert checkpoint["completed_stages"]["inspect"]["job_id"] == result.job_id
        assert checkpoint["completed_stages"]["inspect"]["kind"] == "run"
        assert checkpoint["completed_stages"]["inspect"]["response_text"] == "inspect"
        assert checkpoint["trace"][0]["stage"] == "inspect"

    assert json.loads(checkpoint_path.read_text(encoding="utf-8"))["trace"]
    assert list(checkpoint_path.parent.glob("*.tmp")) == []
    with pytest.raises(RelayError) as exc:
        flow(tmp_path, state_dir=state, flow_id="../evil")
    assert exc.value.code == "invalid_flow_id"


def test_missing_or_corrupt_resume_checkpoint_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(RelayError) as exc:
        flow(tmp_path, state_dir=tmp_path / "state", resume_from="missing")
    assert exc.value.code == "flow_not_found"

    corrupt = tmp_path / "state" / "flows" / "corrupt" / "flow.json"
    corrupt.parent.mkdir(parents=True)
    corrupt.write_text("{not-json", encoding="utf-8")
    with pytest.raises(RelayError) as exc:
        flow(tmp_path, state_dir=tmp_path / "state", resume_from="corrupt")
    assert exc.value.code == "flow_not_found"


def test_dag_resume_skips_success_reruns_failure_and_streams_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    stream = io.StringIO()
    calls: list[str] = []
    reader = agent("fake", role="readonly")
    _install_run_router(
        monkeypatch,
        calls,
        {"one": {"summary": "one original"}, "two": {"state": "gate_failed", "gate_passed": False}},
    )

    with flow(tmp_path, state_dir=state, flow_id="dag-flow", event_stream=stream) as ctx:
        first = ctx.run(reader, "one", stage="one")
        failed = ctx.run(reader, "two", stage="two")
        assert first.ok and not failed.ok

    checkpoint_path = state / "flows" / "dag-flow" / "flow.json"
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert set(checkpoint["completed_stages"]) == {"one"}
    _install_run_router(monkeypatch, calls, {"two": {"summary": "two fixed"}, "three": {}})

    with flow(tmp_path, state_dir=state, resume_from="dag-flow", event_stream=stream) as ctx:
        resumed = ctx.run(reader, "one", stage="one")
        second = ctx.run(reader, "two", stage="two")
        third = ctx.run(reader, "three", stage="three")
        assert ctx.flow_id == "dag-flow"
        assert ctx.trace[0]["resumed"] is True

    assert calls == ["one", "two", "two", "three"]
    assert resumed.job_id == first.job_id
    assert resumed.summary == resumed.response_text == "one original"
    assert second.ok and third.ok
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert checkpoint["resumed_from"] == "dag-flow"
    assert set(checkpoint["completed_stages"]) == {"one", "two", "three"}

    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    event_types = [event["event"] for event in events]
    assert event_types == [
        "flow_started",
        "step_started",
        "step_completed",
        "step_started",
        "step_failed",
        "flow_completed",
        "flow_started",
        "step_skipped_resumed",
        "step_started",
        "step_completed",
        "step_started",
        "step_completed",
        "flow_completed",
    ]
    assert all(event["ts"] for event in events)
    assert events[-1]["flow_id"] == "dag-flow"
    assert events[-1]["total_steps"] == 3 and events[-1]["all_gates_passed"] is True


def test_parallel_resume_skips_only_successful_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    reader = agent("fake", role="readonly")
    tasks = [("a", reader, "A"), ("b", reader, "B")]
    _install_run_router(
        monkeypatch, calls, {"A": {"summary": "A original"}, "B": {"state": "gate_failed", "gate_passed": False}}
    )

    with flow(tmp_path, state_dir=tmp_path / "state", flow_id="parallel-flow") as ctx:
        first = ctx.parallel(tasks, max_workers=1)
        assert first[0].ok and not first[1].ok

    _install_run_router(monkeypatch, calls, {"B": {"summary": "B fixed"}})
    with flow(tmp_path, state_dir=tmp_path / "state", resume_from="parallel-flow") as ctx:
        resumed = ctx.parallel(tasks, max_workers=1)

    assert calls == ["A", "B", "B"]
    assert resumed[0].job_id == first[0].job_id and resumed[0].summary == "A original"
    assert resumed[1].summary == "B fixed" and resumed[1].ok
    assert [entry.get("resumed") for entry in ctx.trace] == [True, None]


def _install_cycle_router(
    monkeypatch: pytest.MonkeyPatch, calls: list[str], outcomes: dict[str, dict[str, Any]]
) -> None:
    def run_cycle(*_args: Any, brief: str, job_id: str | None = None, **_kwargs: Any) -> dict[str, Any]:
        calls.append(brief)
        outcome = outcomes[brief]
        options = {key: value for key, value in outcome.items() if key != "summary"}
        return _payload(job_id or f"job-{len(calls)}", summary=outcome.get("summary", brief), **options)

    monkeypatch.setattr(flow_mod, "run_cycle", run_cycle)
    monkeypatch.setattr(flow_mod.JobStore, "load_job", lambda *_args, **_kwargs: {"rounds": []})


def test_cycle_resume_skips_success_and_reruns_failed_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    worker = agent("fake", role="readonly")
    outcomes = {
        "good": {"summary": "cycle original"},
        "verify": {"state": "verify_failed", "gate_passed": False},
        "budget": {"state": "budget_exceeded", "gate_passed": False},
    }
    _install_cycle_router(monkeypatch, calls, outcomes)

    with flow(tmp_path, state_dir=tmp_path / "state", flow_id="cycle-flow") as ctx:
        good = ctx.cycle(worker, "good", stage="good")
        assert good.ok
        assert not ctx.cycle(worker, "verify", stage="verify").ok
        assert not ctx.cycle(worker, "budget", stage="budget").ok

    _install_cycle_router(
        monkeypatch, calls, {"verify": {"summary": "verify fixed"}, "budget": {"summary": "budget fixed"}}
    )
    with flow(tmp_path, state_dir=tmp_path / "state", resume_from="cycle-flow") as ctx:
        resumed = ctx.cycle(worker, "good", stage="good")
        verify = ctx.cycle(worker, "verify", stage="verify")
        budget = ctx.cycle(worker, "budget", stage="budget")

    assert calls == ["good", "verify", "budget", "verify", "budget"]
    assert resumed.job_id == good.job_id and resumed.summary == "cycle original"
    assert verify.ok and budget.ok
    assert ctx.summary()["all_gates_passed"] is True
