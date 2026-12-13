"""Offline tests for fine-grained phase progress: CLI --stream-events and MCP progress ticks."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from relaypass import runner as runner_mod
from relaypass.cli import main as cli_main
from relaypass.mcp_server import RelaypassMcpServer, serve_stdio
from relaypass.runner_common import (
    PHASE_EVENTS,
    _emit_phase,
    _without_completed,
    make_stderr_event_callback,
)
from relaypass.store import JobStore

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_SPEC = ROOT / "examples" / "flow_pipeline.toml"
TOKEN = "tok-progress"
WORKER = "Done.\nRELAY_STATUS: DONE"
REVIEW_FAIL = "P1: issue.\nREVIEW_VERDICT: FAIL"
REVIEW_PASS = "Looks good.\nREVIEW_VERDICT: PASS"
ALLOW = ["flag.txt", "notes.txt"]

FULL_CYCLE_ORDER = [
    "worker_started", "gate_checked",
    "verify_started", "verify_completed", "fix_round_started",
    "worker_started", "gate_checked",
    "verify_started", "verify_completed",
    "review_started", "gate_checked", "review_completed",
    "fix_round_started",
    "worker_started", "gate_checked",
    "verify_started", "verify_completed",
    "review_started", "gate_checked", "review_completed",
    "completed",
]


def _run_git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "Test User")
    (repo / "flag.txt").write_text("bad\n", encoding="utf-8", newline="\n")
    (repo / "check.py").write_text(
        "import sys\nsys.exit(0 if open('flag.txt').read().strip() == 'ok' else 1)\n",
        encoding="utf-8",
        newline="\n",
    )
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-m", "initial")


def _verify_cmd() -> str:
    return f'"{sys.executable}" check.py'


def _cycle_script(path: Path) -> Path:
    """Verify fails -> fix passes verify -> review FAIL -> fix -> review PASS."""
    path.write_text(
        json.dumps([
            {"session_id": "cycle-session", "writes": {"flag.txt": "still-bad\n"}, "response": WORKER},
            {"expect_resume": True, "writes": {"flag.txt": "ok\n"}, "response": WORKER},
            {"expect_role": "reviewer", "response": REVIEW_FAIL},
            {"expect_resume": True, "writes": {"notes.txt": "fixed\n"}, "response": WORKER},
            {"expect_role": "reviewer", "response": REVIEW_PASS},
        ]),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def cycle_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(_cycle_script(tmp_path / "cycle.json")))
    return repo


def _cycle_kwargs() -> dict[str, Any]:
    return {
        "backend": "fake",
        "brief": "Fix flag",
        "allow_globs": ALLOW,
        "verify_cmds": [_verify_cmd()],
        "enforce_verify": True,
        "max_fix_rounds": 2,
        "review": True,
        "quiet": True,
    }


def _without_ts(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in event.items() if k != "ts"} for event in events]


def _typed(events: list[dict[str, Any]], event_type: str) -> list[dict[str, Any]]:
    return [event for event in events if event["event"] == event_type]


# --- shared helpers ---------------------------------------------------------------------------


def test_phase_helpers_filter_completed_and_stream_ndjson() -> None:
    assert len(PHASE_EVENTS) == 8 and PHASE_EVENTS[-1] == "completed"
    assert _emit_phase(None, "worker_started", job_id="j") is None
    assert _without_completed(None) is None

    forwarded: list[dict[str, Any]] = []
    event = _emit_phase(_without_completed(forwarded.append), "gate_checked", job_id="j", passed=True)
    assert event is not None and event["event"] == "gate_checked" and "ts" in event
    _emit_phase(_without_completed(forwarded.append), "completed", job_id="j")
    assert [e["event"] for e in forwarded] == ["gate_checked"]

    sink = io.StringIO()
    callback = make_stderr_event_callback(sink)
    callback({"event": "worker_started", "job_id": "j", "round_index": 1})
    callback({"event": "completed", "job_id": "j", "note": "dóné"})
    lines = sink.getvalue().splitlines()
    assert lines == [
        '{"event":"worker_started","job_id":"j","round_index":1}',
        '{"event":"completed","job_id":"j","note":"dóné"}',
    ]
    assert make_stderr_event_callback() is not None


# --- runner Python API ------------------------------------------------------------------------


def test_start_and_reply_emit_exact_phase_payloads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"session_id": "s-1", "writes": {"flag.txt": "updated\n"}, "response": WORKER}),
    )
    store = JobStore(tmp_path / "state")
    events: list[dict[str, Any]] = []
    started = runner_mod.start_job(
        store, cwd=repo, brief="Fix flag", backend="fake", job_id="job-api", allow_globs=ALLOW,
        quiet=True, on_event=events.append,
    )
    jid = started["job_id"]
    assert started["state"] == "awaiting_review"
    assert _without_ts(events) == [
        {"event": "worker_started", "job_id": jid, "round_index": 1, "role": "worker", "backend": "fake",
         "model": "fake-worker", "resuming": False},
        {"event": "gate_checked", "job_id": jid, "round_index": 1, "role": "worker", "passed": True,
         "touched_count": 1, "violations_count": 0},
        {"event": "completed", "job_id": jid, "state": "awaiting_review", "operation": "start", "rounds_count": 1},
    ]
    assert all(isinstance(event["ts"], str) for event in events)

    events.clear()
    replied = runner_mod.reply_job(store, job_id=jid, message="continue", quiet=True, on_event=events.append)
    assert replied["state"] == "awaiting_review"
    worker, gate, completed = _without_ts(events)
    assert worker["event"] == "worker_started" and worker["resuming"] is True and worker["round_index"] == 2
    assert worker["backend"] == "fake" and worker["model"] == "fake-worker"
    assert gate == {"event": "gate_checked", "job_id": jid, "round_index": 2, "role": "worker", "passed": True,
                    "touched_count": 1, "violations_count": 0}
    assert completed == {"event": "completed", "job_id": jid, "state": "awaiting_review", "operation": "reply",
                         "rounds_count": 2}


def test_review_job_emits_review_phases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (tmp_path / "review.json").write_text(
        json.dumps([
            {"session_id": "s-1", "writes": {"flag.txt": "ok\n"}, "response": WORKER},
            {"expect_role": "reviewer", "response": REVIEW_PASS, "duration_ms": 7},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(tmp_path / "review.json"))
    store = JobStore(tmp_path / "state")
    jid = runner_mod.start_job(
        store, cwd=repo, brief="Fix flag", backend="fake", job_id="job-review", allow_globs=ALLOW, quiet=True
    )["job_id"]
    events: list[dict[str, Any]] = []
    reviewed = runner_mod.review_job(store, job_id=jid, reviewer_backend="fake", quiet=True, on_event=events.append)
    assert reviewed["state"] == "ready_for_final_review"
    assert _without_ts(events) == [
        {"event": "review_started", "job_id": jid, "round_index": 2, "backend": "fake", "model": "fake-reviewer",
         "resuming": False},
        {"event": "gate_checked", "job_id": jid, "round_index": 2, "role": "reviewer", "passed": True,
         "touched_count": 0, "violations_count": 0},
        {"event": "review_completed", "job_id": jid, "round_index": 2, "backend": "fake", "model": "fake-reviewer",
         "verdict": "PASS", "gate_passed": True, "duration_ms": 7},
        {"event": "completed", "job_id": jid, "state": "ready_for_final_review", "operation": "review",
         "rounds_count": 2},
    ]


def test_cycle_emits_all_phases_in_order_with_single_completed(tmp_path: Path, cycle_env: Path) -> None:
    store = JobStore(tmp_path / "state")
    events: list[dict[str, Any]] = []
    result = runner_mod.run_cycle(store, cwd=cycle_env, on_event=events.append, **_cycle_kwargs())
    assert result["state"] == "ready_for_final_review"
    assert [event["event"] for event in events] == FULL_CYCLE_ORDER
    assert [event for event in events if event["event"] == "completed"] == [{
        "ts": events[-1]["ts"], "event": "completed", "job_id": result["job_id"], "state": "ready_for_final_review",
        "operation": "cycle", "rounds_count": result["rounds_count"],
    }]
    fixes = _without_ts(_typed(events, "fix_round_started"))
    assert fixes == [
        {"event": "fix_round_started", "job_id": result["job_id"], "attempt": 1, "max_fixes": 2, "reason": "verify_failed"},
        {"event": "fix_round_started", "job_id": result["job_id"], "attempt": 2, "max_fixes": 2, "reason": "review_failed"},
    ]
    verify = _without_ts(_typed(events, "verify_completed"))
    assert [v["passed"] for v in verify] == [False, True, True]
    assert verify[0] == {"event": "verify_completed", "job_id": result["job_id"], "passed": False,
                         "commands_count": 1, "failed_count": 1}
    assert _without_ts(_typed(events, "verify_started"))[0] == {
        "event": "verify_started", "job_id": result["job_id"], "commands_count": 1
    }
    assert [r["verdict"] for r in _typed(events, "review_completed")] == ["FAIL", "PASS"]


def test_runner_api_is_unchanged_without_callback(tmp_path: Path, cycle_env: Path) -> None:
    store = JobStore(tmp_path / "state")
    result = runner_mod.run_cycle(store, cwd=cycle_env, **_cycle_kwargs())
    assert result["state"] == "ready_for_final_review"
    assert result["rounds_count"] == 5


# --- CLI --stream-events ----------------------------------------------------------------------


def _stream_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    code = cli_main([*argv, "--stream-events"])
    captured = capsys.readouterr()
    assert captured.out.count("\n") == 1 and captured.out.endswith("\n")
    payload = json.loads(captured.out)
    # Every stderr line must parse as JSON: no plain "[relaypass] ..." progress lines may leak in.
    events = [json.loads(line) for line in captured.err.splitlines() if line]
    return code, payload, events


def test_cli_start_reply_review_stream_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (tmp_path / "steps.json").write_text(
        json.dumps([
            {"session_id": "s-1", "writes": {"flag.txt": "updated\n"}, "response": WORKER},
            {"expect_resume": True, "writes": {"flag.txt": "ok\n"}, "response": WORKER},
            {"expect_role": "reviewer", "response": REVIEW_PASS},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(tmp_path / "steps.json"))
    common = ["--state-dir", str(tmp_path / "state")]

    code, payload, events = _stream_cli(
        ["start", *common, "--cwd", str(repo), "--backend", "fake", "--brief", "Fix flag", "--allow", "flag.txt"], capsys
    )
    assert code == 0 and payload["state"] == "awaiting_review"
    assert [event["event"] for event in events] == ["worker_started", "gate_checked", "completed"]
    assert events[0]["resuming"] is False and events[-1]["operation"] == "start"
    assert all(event["job_id"] == payload["job_id"] for event in events)
    jid = payload["job_id"]

    code, payload, events = _stream_cli(["reply", *common, jid, "--message", "continue"], capsys)
    assert code == 0 and payload["state"] == "awaiting_review"
    assert [event["event"] for event in events] == ["worker_started", "gate_checked", "completed"]
    assert events[0]["resuming"] is True and events[-1]["operation"] == "reply"

    code, payload, events = _stream_cli(["review", *common, jid, "--backend", "fake"], capsys)
    assert code == 0 and payload["state"] == "ready_for_final_review"
    assert [event["event"] for event in events] == ["review_started", "gate_checked", "review_completed", "completed"]
    assert events[-1]["operation"] == "review" and events[2]["verdict"] == "PASS"


def test_cli_cycle_stream_events_emits_full_phase_sequence(tmp_path: Path, cycle_env: Path, capsys) -> None:
    code, payload, events = _stream_cli(
        [
            "cycle", "--state-dir", str(tmp_path / "state"), "--cwd", str(cycle_env), "--backend", "fake",
            "--brief", "Fix flag", "--allow", "flag.txt", "--allow", "notes.txt", "--verify-cmd", _verify_cmd(),
            "--enforce-verify", "--max-fix-rounds", "2", "--review",
        ],
        capsys,
    )
    assert code == 0 and payload["state"] == "ready_for_final_review"
    assert [event["event"] for event in events] == FULL_CYCLE_ORDER
    assert sum(event["event"] == "completed" for event in events) == 1
    assert all(isinstance(event["ts"], str) for event in events)


def test_cli_without_stream_events_keeps_stderr_quiet(tmp_path: Path, cycle_env: Path, capsys) -> None:
    code = cli_main(
        [
            "cycle", "--state-dir", str(tmp_path / "state"), "--cwd", str(cycle_env), "--backend", "fake",
            "--brief", "Fix flag", "--allow", "flag.txt", "--allow", "notes.txt", "--verify-cmd", _verify_cmd(),
            "--enforce-verify", "--max-fix-rounds", "2", "--review", "--quiet",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0 and captured.err == ""
    assert json.loads(captured.out)["state"] == "ready_for_final_review"


# --- MCP notifications/progress ---------------------------------------------------------------


def _request(params: dict[str, Any], request_id: Any = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": params}


def _header_frame(body: bytes) -> bytes:
    return b"Content-Length: %d\r\n\r\n%s" % (len(body), body)


def _parse_frames(data: bytes) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    while data:
        head, separator, rest = data.partition(b"\r\n\r\n")
        assert separator and head.startswith(b"Content-Length: ")
        length = int(head.split(b":", 1)[1])
        messages.append(json.loads(rest[:length].decode("utf-8")))
        data = rest[length:]
    return messages


def _run_stdio(request: dict[str, Any], *, framed: bool, server: RelaypassMcpServer) -> list[dict[str, Any]]:
    body = json.dumps(request).encode("utf-8")
    source = io.BytesIO(_header_frame(body) if framed else body + b"\n")
    sink = io.BytesIO()
    assert serve_stdio(server, stdin=source, stdout=sink) == 0
    data = sink.getvalue()
    if framed:
        return _parse_frames(data)
    assert b"Content-Length" not in data
    return [json.loads(line) for line in data.decode("utf-8").splitlines() if line]


def _progress(messages: list[dict[str, Any]]) -> list[int]:
    for message in messages[:-1]:
        assert message["method"] == "notifications/progress"
        assert message["params"]["progressToken"] == TOKEN and message["params"]["total"] == 100
    assert "id" in messages[-1] and "method" not in messages[-1]
    return [message["params"]["progress"] for message in messages[:-1]]


def _result_payload(message: dict[str, Any]) -> dict[str, Any]:
    assert message["result"]["isError"] is False
    return json.loads(message["result"]["content"][0]["text"])


def _tool_call(name: str, arguments: dict[str, Any], *, token: bool = True) -> dict[str, Any]:
    params: dict[str, Any] = {"name": name, "arguments": arguments}
    if token:
        params["_meta"] = {"progressToken": TOKEN}
    return _request(params)


def _cycle_arguments(repo: Path) -> dict[str, Any]:
    return {
        "cwd": str(repo), "brief": "Fix flag", "backend": "fake", "allow": ALLOW, "verify_cmds": [_verify_cmd()],
        "enforce_verify": True, "max_fix_rounds": 2, "review": True,
    }


@pytest.mark.parametrize("framed", [False, True])
def test_mcp_start_streams_monotonic_progress_ticks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, framed: bool) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT", json.dumps({"session_id": "s-1", "writes": {"flag.txt": "updated\n"}, "response": WORKER})
    )
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))
    request = _tool_call("relaypass_start", {"cwd": str(repo), "brief": "Fix flag", "backend": "fake", "allow": ALLOW})
    messages = _run_stdio(request, framed=framed, server=server)
    assert _progress(messages) == [0, 15, 35, 95, 100]
    texts = [message["params"]["message"] for message in messages[:-1]]
    assert texts[0] == "Starting relaypass_start" and texts[-1] == "Completed relaypass_start"
    assert texts[1] == "relaypass_start: worker_started round=1" and texts[3] == "relaypass_start: completed"
    assert _result_payload(messages[-1])["state"] == "awaiting_review"


@pytest.mark.parametrize("framed", [False, True])
def test_mcp_cycle_streams_a_tick_for_every_phase(tmp_path: Path, cycle_env: Path, framed: bool) -> None:
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))
    messages = _run_stdio(_tool_call("relaypass_cycle", _cycle_arguments(cycle_env)), framed=framed, server=server)
    values = _progress(messages)
    assert values[0] == 0 and values[-1] == 100
    middle = values[1:-1]
    # One tick per event until the monotonic cursor saturates at 95; later events are deduplicated.
    assert len(FULL_CYCLE_ORDER) - 3 <= len(middle) <= len(FULL_CYCLE_ORDER)
    assert all(0 < value < 100 for value in middle)
    assert middle == sorted(set(middle))
    assert middle[0] == 15 and middle[-1] == 95
    assert _result_payload(messages[-1])["state"] == "ready_for_final_review"


@pytest.mark.parametrize("framed", [False, True])
def test_mcp_reply_and_review_stream_progress_ticks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, framed: bool) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (tmp_path / "steps.json").write_text(
        json.dumps([
            {"session_id": "s-1", "writes": {"flag.txt": "updated\n"}, "response": WORKER},
            {"expect_resume": True, "writes": {"flag.txt": "ok\n"}, "response": WORKER},
            {"expect_role": "reviewer", "response": REVIEW_PASS},
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(tmp_path / "steps.json"))
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))
    started = _run_stdio(
        _tool_call("relaypass_start", {"cwd": str(repo), "brief": "Fix flag", "backend": "fake", "allow": ALLOW}, token=False),
        framed=framed,
        server=server,
    )
    assert len(started) == 1
    jid = _result_payload(started[0])["job_id"]

    reply = _run_stdio(
        _tool_call("relaypass_reply", {"job_id": jid, "message": "continue"}), framed=framed, server=server
    )
    assert _progress(reply) == [0, 15, 35, 95, 100]
    assert _result_payload(reply[-1])["state"] == "awaiting_review"

    review = _run_stdio(
        _tool_call("relaypass_review", {"job_id": jid, "backend": "fake"}), framed=framed, server=server
    )
    # review_started=65, gate_checked advances by 1 (target 35 < current), review_completed=85, completed=95
    assert _progress(review) == [0, 65, 66, 85, 95, 100]
    assert _result_payload(review[-1])["state"] == "ready_for_final_review"


@pytest.mark.parametrize("framed", [False, True])
def test_mcp_flow_run_streams_step_progress_ticks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, framed: bool) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.delenv("RELAYPASS_FAKE_SCRIPT", raising=False)
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))
    request = _tool_call(
        "relaypass_flow_run",
        {"spec_path": str(EXAMPLE_SPEC), "cwd": str(repo), "flow_id": "phase-flow", "max_workers": 1},
    )
    messages = _run_stdio(request, framed=framed, server=server)
    values = _progress(messages)
    assert values[0] == 0 and values[-1] == 100
    middle = values[1:-1]
    assert len(middle) >= 4 and all(0 < value < 100 for value in middle)
    assert middle == sorted(set(middle)) and middle[-1] == 95
    texts = [message["params"]["message"] for message in messages[:-1]]
    assert "relaypass_flow_run: flow_started" in texts
    assert any("relaypass_flow_run: step_started stage=" in text and text.endswith("architecture") for text in texts)
    assert "relaypass_flow_run: flow_completed" in texts
    assert _result_payload(messages[-1])["ok"] is True


@pytest.mark.parametrize("framed", [False, True])
def test_mcp_flow_run_dry_run_only_emits_endpoints(tmp_path: Path, framed: bool) -> None:
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))
    request = _tool_call("relaypass_flow_run", {"spec_path": str(EXAMPLE_SPEC), "cwd": str(tmp_path), "dry_run": True})
    messages = _run_stdio(request, framed=framed, server=server)
    assert _progress(messages) == [0, 100]
    assert _result_payload(messages[-1])["dry_run"] is True


@pytest.mark.parametrize("framed", [False, True])
def test_mcp_streaming_tools_emit_nothing_without_progress_token(tmp_path: Path, cycle_env: Path, framed: bool) -> None:
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))
    messages = _run_stdio(_tool_call("relaypass_cycle", _cycle_arguments(cycle_env), token=False), framed=framed, server=server)
    assert len(messages) == 1
    assert messages[0]["id"] == 1
    assert _result_payload(messages[0])["state"] == "ready_for_final_review"
