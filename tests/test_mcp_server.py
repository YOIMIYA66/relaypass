"""Offline tests for the zero-dependency built-in MCP stdio server."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import relaypass
from relaypass import mcp_server, mcp_tools
from relaypass.mcp_server import RelaypassMcpServer, serve_stdio
from relaypass.store import JobStore

EXPECTED_TOOLS = {
    "relaypass_probe",
    "relaypass_doctor",
    "relaypass_start",
    "relaypass_reply",
    "relaypass_review",
    "relaypass_cycle",
    "relaypass_status",
    "relaypass_report",
    "relaypass_jobs",
    "relaypass_apply",
    "relaypass_accept",
    "relaypass_revert",
    "relaypass_cancel",
    "relaypass_prune",
    "relaypass_flow_run",
    "relaypass_dispatch",
    "relaypass_poll",
    "relaypass_wait",
    "relaypass_repo_status",
    "relaypass_repo_diff",
    "relaypass_repo_read",
    "relaypass_stats",
    "relaypass_validate",
    "relaypass_thread_create",
    "relaypass_artifact_put",
    "relaypass_artifact_get",
    "relaypass_artifact_list",
    "relaypass_thread_update",
    "relaypass_thread_list",
    "relaypass_thread_get",
    "relaypass_post_message",
    "relaypass_inbox",
    "relaypass_request_decision",
    "relaypass_submit_decision",
    "relaypass_decisions",
    "relaypass_submit_review",
    "relaypass_request_revision",
    "relaypass_approve",
    "relaypass_approvals",
    "relaypass_reserve_files",
}


@pytest.fixture(autouse=True)
def _isolated_default_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A server built without a store must never touch the real default state directory.
    monkeypatch.setattr(mcp_server, "JobStore", lambda: JobStore(tmp_path / "default-state"))


def _request(method: str, params: dict[str, Any] | None = None, request_id: Any = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        message["params"] = params
    if request_id is not None:
        message["id"] = request_id
    return message


def _call(server: RelaypassMcpServer, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    response = server.handle_message(_request("tools/call", {"name": name, "arguments": arguments}))
    assert "error" not in response
    result: dict[str, Any] = response["result"]
    assert result["content"][0]["type"] == "text"
    text = json.loads(result["content"][0]["text"])
    if result["isError"]:
        assert "structuredContent" not in result
        assert set(text) == {"error"}
    else:
        assert text == result["structuredContent"]
    return result


def _seed_job(store: JobStore, job_id: str = "job-seed-1", **extra: Any) -> dict[str, Any]:
    job = {
        "job_id": job_id,
        "state": "done",
        "cwd": str(store.root),
        "role": "worker",
        "backend": "fake",
        "model": "fake-model",
        "effort": None,
        "touched_files": ["src/a.py"],
        "updated_at": "2026-01-01T00:00:00+00:00",
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    job.update(extra)
    return store.create_job(job)


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for args in (("init",), ("config", "user.email", "test@example.com"), ("config", "user.name", "Test User")):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "src.py").write_text("print('ok')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)


def _ndjson(*messages: bytes) -> io.BytesIO:
    return io.BytesIO(b"".join(line + b"\n" for line in messages))


def _header_frames(*bodies: bytes) -> bytes:
    return b"".join(b"Content-Length: %d\r\n\r\n%s" % (len(body), body) for body in bodies)


def _parse_one_frame(data: bytes) -> tuple[dict[str, Any], bytes]:
    head, _, rest = data.partition(b"\r\n\r\n")
    length = int(head.split(b":", 1)[1])
    return json.loads(rest[:length].decode("utf-8")), rest[length:]


def _parse_frames(data: bytes) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    while data:
        response, data = _parse_one_frame(data)
        out.append(response)
    return out


def _parse_ndjson(data: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in data.decode("utf-8").splitlines() if line]


# ---- initialize / ping / notifications ----


@pytest.mark.parametrize("requested", ["2025-03-26", "2024-11-05"])
def test_initialize_negotiates_supported_protocol_versions(requested: str):
    server = RelaypassMcpServer(server_version="9.9.9")
    response = server.handle_message(_request("initialize", {"protocolVersion": requested, "clientInfo": {"name": "c"}}))
    assert response["id"] == 1
    assert response["result"] == {
        "protocolVersion": requested,
        "capabilities": {
            "tools": {"listChanged": False},
            "resources": {"listChanged": False, "subscribe": False},
            "prompts": {"listChanged": False},
        },
        "serverInfo": {"name": "relaypass", "version": "9.9.9"},
        "instructions": mcp_server.SERVER_INSTRUCTIONS,
    }


def test_server_instructions_cover_decision_writeback_and_commit_range_diffs():
    text = mcp_server.SERVER_INSTRUCTIONS
    assert isinstance(text, str) and text.strip()
    assert "relaypass_submit_decision" in text
    assert "base_ref" in text and "head_ref" in text and ".." in text
    for token in ("relaypass_thread_get", "relaypass_decisions", "relaypass_inbox", "relaypass_repo_status",
                  "relaypass_repo_diff", "relaypass_repo_read", "writeback_verified", "expected_head"):
        assert token in text


@pytest.mark.parametrize("params", [{"protocolVersion": "1999-01-01"}, {}, None])
def test_initialize_falls_back_to_latest_supported_protocol(params: dict[str, Any] | None):
    server = RelaypassMcpServer(server_name="relaypass-测试")
    result = server.handle_message(_request("initialize", params))["result"]
    assert result["protocolVersion"] == mcp_server.SUPPORTED_PROTOCOL_VERSIONS[0]
    assert result["serverInfo"] == {"name": "relaypass-测试", "version": relaypass.__version__}


def test_ping_returns_empty_object_and_echoes_id():
    assert RelaypassMcpServer().handle_message(_request("ping", request_id="abc")) == {
        "jsonrpc": "2.0",
        "id": "abc",
        "result": {},
    }


@pytest.mark.parametrize(
    "message",
    [
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7}},
        {"jsonrpc": "2.0", "method": "ping"},
        {"jsonrpc": "2.0", "method": "tools/list"},
        {"jsonrpc": "2.0", "method": "unknown/notifications"},
    ],
)
def test_notifications_never_get_a_response(message: dict[str, Any]):
    assert RelaypassMcpServer().handle_message(message) is None


# ---- JSON-RPC envelope ----


@pytest.mark.parametrize(
    "message",
    [{"method": "ping", "id": 1}, {"jsonrpc": "1.0", "method": "ping", "id": 1}, {"jsonrpc": "2.0", "id": 1},
     {"jsonrpc": "2.0", "method": 5, "id": 1}, [], "ping"],
)
def test_invalid_envelope_returns_invalid_request(message: Any):
    assert RelaypassMcpServer().handle_message(message) == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32600, "message": "Invalid Request"},
    }


def test_unknown_method_and_invalid_params_are_jsonrpc_errors():
    server = RelaypassMcpServer()
    assert server.handle_message(_request("does/not/exist", request_id=3))["error"]["code"] == -32601
    assert server.handle_message(_request("tools/list", ["not", "an", "object"]))["error"]["code"] == -32602
    for params in ({}, {"name": 5}, {"name": "relaypass_ping"}, {"name": "relaypass_status", "arguments": ["x"]}):
        response = server.handle_message(_request("tools/call", params, request_id=4))
        assert response["error"]["code"] == -32602
        assert response["id"] == 4


def test_unknown_tool_is_a_jsonrpc_invalid_params_error():
    response = RelaypassMcpServer().handle_message(_request("tools/call", {"name": "relaypass_nothing"}, request_id=9))
    assert response["id"] == 9
    assert response["error"]["code"] == -32602
    assert response["error"]["data"]["code"] == "unknown_tool"


# ---- tools/list ----


def test_tools_list_declares_all_fifteen_valid_schemas():
    tools = RelaypassMcpServer().handle_message(_request("tools/list"))["result"]["tools"]
    assert {tool["name"] for tool in tools} == EXPECTED_TOOLS
    assert len(tools) == 40
    expected_annotation_keys = {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}
    for tool in tools:
        assert isinstance(tool["description"], str) and tool["description"]
        annotations = tool["annotations"]
        assert set(annotations) == expected_annotation_keys
        assert all(isinstance(value, bool) for value in annotations.values())
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert set(schema["required"]) <= set(schema["properties"])
        for prop in schema["properties"].values():
            assert prop["type"] in {"string", "boolean", "integer", "number", "array", "object"}
            assert prop["description"]


def test_tools_list_returns_defensive_copies():
    tools = mcp_tools.list_tool_definitions()
    tools[0]["name"] = "mutated"
    tools[0]["inputSchema"]["properties"]["injected"] = {"type": "string"}
    tools[0]["annotations"]["readOnlyHint"] = False
    assert mcp_tools.list_tool_definitions()[0]["name"] == "relaypass_probe"
    assert "injected" not in mcp_tools.MCP_TOOLS[0]["inputSchema"]["properties"]
    assert mcp_tools.MCP_TOOLS[0]["annotations"]["readOnlyHint"] is True


def test_hub_review_workflow_tool_descriptions_guide_decision_writeback():
    tools = {tool["name"]: tool for tool in mcp_tools.list_tool_definitions()}
    assert "relaypass_submit_decision" in tools["relaypass_decisions"]["description"]
    assert "relaypass_submit_decision" in tools["relaypass_thread_get"]["description"]
    assert "writeback_verified" in tools["relaypass_submit_decision"]["description"]


# ---- tools/call ----


def test_probe_uses_real_fake_backend_and_honors_use_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = JobStore(tmp_path / "state")
    result = _call(RelaypassMcpServer(store), "relaypass_probe", {"backends": ["fake"], "use_cache": False})
    assert result["isError"] is False
    assert result["structuredContent"]["backends"]["fake"]["available"] is True

    calls: list[dict[str, Any]] = []

    def fake_probe(names: list[str] | None = None, *, binaries: dict[str, str] | None = None) -> dict[str, Any]:
        calls.append({"names": names, "binaries": binaries})
        return {"backends": {}}

    def fake_cached(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append({"args": args, "kwargs": kwargs})
        return {"backends": {}, "cache": {"enabled": True}}

    monkeypatch.setattr(mcp_tools, "probe_backends", fake_probe)
    monkeypatch.setattr(mcp_tools, "probe_backends_cached", fake_cached)
    server = RelaypassMcpServer(store)

    assert _call(server, "relaypass_probe", {"backends": ["fake"], "use_cache": False})["structuredContent"] == {
        "backends": {}
    }
    assert _call(server, "relaypass_probe")["structuredContent"] == {"backends": {}, "cache": {"enabled": True}}
    assert calls == [
        {"names": ["fake"], "binaries": None},
        {"args": (None,), "kwargs": {"cache_path": store.root / "probe_cache.json"}},
    ]


def test_doctor_maps_arguments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls: list[dict[str, Any]] = []

    def fake_doctor(store: JobStore, **kwargs: Any) -> dict[str, Any]:
        calls.append({"store": store, **kwargs})
        return {"status": "ok"}

    monkeypatch.setattr(mcp_tools, "run_doctor", fake_doctor)
    store = JobStore(tmp_path / "state")
    result = _call(RelaypassMcpServer(store), "relaypass_doctor", {"cwd": str(tmp_path), "backends": ["fake"], "use_cache": False})
    assert result["structuredContent"] == {"status": "ok"}
    assert calls == [{"store": store, "cwd": tmp_path, "backends": ["fake"], "use_cache": False}]
    assert _call(RelaypassMcpServer(store), "relaypass_doctor")["structuredContent"] == {"status": "ok"}
    assert calls[1] == {"store": store, "cwd": None, "backends": None, "use_cache": True}


def test_status_and_jobs_read_persisted_jobs(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    _seed_job(store, state="ready_for_final_review")
    server = RelaypassMcpServer(store)

    status = _call(server, "relaypass_status", {"job_id": "job-seed-1"})["structuredContent"]
    assert status["job_id"] == "job-seed-1"
    assert status["state"] == "ready_for_final_review"
    assert status["touched_files"] == ["src/a.py"]

    jobs = _call(server, "relaypass_jobs", {"limit": 5})["structuredContent"]
    assert jobs["active_count"] == 0
    assert [job["job_id"] for job in jobs["jobs"]] == ["job-seed-1"]
    assert jobs["jobs"][0]["state"] == "ready_for_final_review"


def test_jobs_default_limit_is_twenty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls: list[int] = []

    def fake_list(store: JobStore, *, limit: int = 30) -> dict[str, Any]:
        calls.append(limit)
        return {"jobs": []}

    monkeypatch.setattr(mcp_tools, "list_jobs_summary", fake_list)
    assert _call(RelaypassMcpServer(JobStore(tmp_path / "state")), "relaypass_jobs")["structuredContent"] == {"jobs": []}
    assert calls == [20]


def test_prune_defaults_to_a_live_sweep_and_honors_dry_run(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    _seed_job(store, "job-old", updated_at="2020-01-01T00:00:00+00:00", created_at="2020-01-01T00:00:00+00:00")
    server = RelaypassMcpServer(store)

    preview = _call(server, "relaypass_prune", {"older_than_days": 1, "dry_run": True})["structuredContent"]
    assert preview["dry_run"] is True
    assert [entry["job_id"] for entry in preview["pruned"]] == ["job-old"]
    assert store.job_file("job-old").is_file()

    swept = _call(server, "relaypass_prune", {"keep_last": 0})["structuredContent"]
    assert swept["dry_run"] is False
    assert swept["pruned_count"] == 1
    assert not store.job_file("job-old").exists()


def test_repo_diff_tool_passes_head_ref_end_to_end(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    first = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    (repo / "src.py").write_text("print('second')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "second"], check=True, capture_output=True)
    second = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    (repo / "src.py").write_text("print('working-tree')\n", encoding="utf-8")

    server = RelaypassMcpServer(JobStore(tmp_path / "state"))
    tools = {tool["name"]: tool for tool in mcp_tools.list_tool_definitions()}
    assert "head_ref" in tools["relaypass_repo_diff"]["inputSchema"]["properties"]
    result = _call(
        server,
        "relaypass_repo_diff",
        {"cwd": str(repo), "base_ref": first, "head_ref": second},
    )
    assert result["isError"] is False
    payload = result["structuredContent"]
    assert payload["base_ref"] == first
    assert payload["head_ref"] == second
    assert "+print('second')" in payload["diff"]
    assert "working-tree" not in payload["diff"]


def test_start_runs_a_real_gated_job_through_the_fake_backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", json.dumps({"response": "Done.\nRELAY_STATUS: DONE"}))
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))

    result = _call(
        server,
        "relaypass_start",
        {"cwd": str(repo), "brief": "Inspect the repo", "backend": "fake", "role": "readonly", "timeout": 60},
    )
    assert result["isError"] is False
    job = result["structuredContent"]
    assert job["job_id"].startswith("fake-readonly-")
    assert job["state"] == "completed"
    assert job["role"] == "readonly"
    assert server.store.load_job(job["job_id"])["state"] == "completed"
    assert server.store.active_slots() == {}


def test_start_argument_mapping_and_quiet_runner_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls: dict[str, Any] = {}

    def record(name: str) -> Any:
        def handler(store: JobStore, **kwargs: Any) -> dict[str, Any]:
            calls[name] = kwargs
            return {"ok": name}

        return handler

    for name in ("start_job", "reply_job", "review_job", "run_cycle"):
        monkeypatch.setattr(mcp_tools, name, record(name))
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))

    start_args = {
        "cwd": str(tmp_path),
        "brief": "Fix it",
        "backend": "fake",
        "model": "m",
        "effort": "high",
        "allow": ["src/**"],
        "deny": ["secrets/**"],
        "verify_cmds": ["pytest -q"],
        "enforce_verify": True,
        "worktree": True,
        "allow_commit": True,
        "allow_non_git": True,
        "timeout": 30,
    }
    assert _call(server, "relaypass_start", start_args)["structuredContent"] == {"ok": "start_job"}
    assert calls["start_job"] == {
        "cwd": tmp_path,
        "brief": "Fix it",
        "backend": "fake",
        "role": "worker",
        "model": "m",
        "effort": "high",
        "job_id": None,
        "allow_globs": ["src/**"],
        "deny_globs": ["secrets/**"],
        "verify_cmds": ["pytest -q"],
        "forbid_commit": False,
        "allow_non_git": True,
        "enforce_verify": True,
        "use_worktree": True,
        "worktree_mode": None,
        "protect_default_branch": False,
        "max_files_changed": None,
        "max_diff_lines": None,
        "block_secrets": False,
        "quiet": True,
        "timeout": 30,
    }
    assert _call(server, "relaypass_start", {"cwd": str(tmp_path), "brief": "b", "backend": "fake"})["structuredContent"]
    assert calls["start_job"]["forbid_commit"] is True
    assert calls["start_job"]["timeout"] == 900

    assert _call(server, "relaypass_reply", {"job_id": "job-1", "message": "go on"})["structuredContent"]
    assert calls["reply_job"] == {"job_id": "job-1", "message": "go on", "quiet": True, "timeout": 900}

    assert _call(server, "relaypass_review", {"job_id": "job-1", "backend": "fake", "model": "rm", "effort": "low"})["structuredContent"]
    assert calls["review_job"] == {
        "job_id": "job-1",
        "reviewer_backend": "fake",
        "reviewer_model": "rm",
        "reviewer_effort": "low",
        "verify_cmds": None,
        "resume_reviewer": None,
        "quiet": True,
        "timeout": 900,
    }

    assert _call(server, "relaypass_cycle", {"cwd": str(tmp_path), "brief": "b", "backend": "fake", "max_fix_rounds": 2, "max_cost_usd": 1.5})["structuredContent"]
    cycle = calls["run_cycle"]
    assert cycle["review"] is True
    assert cycle["enforce_verify"] is None
    assert cycle["max_fix_rounds"] == 2
    assert cycle["max_cost_usd"] == 1.5
    assert cycle["max_credits"] is None
    assert cycle["quiet"] is True
    assert cycle["timeout"] == 900
    assert _call(server, "relaypass_cycle", {"cwd": str(tmp_path), "brief": "b", "backend": "fake", "review": False, "enforce_verify": True})
    assert calls["run_cycle"]["review"] is False
    assert calls["run_cycle"]["enforce_verify"] is True


def test_apply_overlap_check_and_patch_apply_mapping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = JobStore(tmp_path / "state")
    _seed_job(store, "job-a", touched_files=["src/a.py", "src/b.py"])
    _seed_job(store, "job-b", touched_files=["src/b.py"])
    server = RelaypassMcpServer(store)

    overlaps = _call(server, "relaypass_apply", {"check_overlaps": True, "job_ids": ["job-a", "job-b"]})["structuredContent"]
    assert overlaps == {"job_ids": ["job-a", "job-b"], "has_overlaps": True, "overlaps": {"src/b.py": ["job-a", "job-b"]}}

    calls: list[dict[str, Any]] = []

    def fake_apply(store: JobStore, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"applied": True}

    monkeypatch.setattr(mcp_tools, "apply_job_patch", fake_apply)
    args = {"job_id": "job-a", "target_cwd": str(tmp_path), "check": True, "three_way": False, "accept": True}
    assert _call(server, "relaypass_apply", args)["structuredContent"] == {"applied": True}
    assert calls == [{
        "job_id": "job-a",
        "target_cwd": tmp_path,
        "check_only": True,
        "three_way": False,
        "accept_after": True,
    }]
    assert _call(server, "relaypass_apply", {"job_ids": ["job-b"]})["structuredContent"] == {"applied": True}
    assert calls[1] == {"job_id": "job-b", "target_cwd": None, "check_only": False, "three_way": True, "accept_after": False}


def test_admin_tools_map_arguments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls: dict[str, dict[str, Any]] = {}

    def record(name: str) -> Any:
        def handler(store: JobStore, **kwargs: Any) -> dict[str, Any]:
            calls[name] = kwargs
            return {"ok": name}

        return handler

    for name in ("accept_job", "revert_job", "cancel_job"):
        monkeypatch.setattr(mcp_tools, name, record(name))
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))

    assert _call(server, "relaypass_accept", {"job_id": "j", "note": "looks good", "keep_worktree": True})["structuredContent"]
    assert calls["accept_job"] == {"job_id": "j", "note": "looks good", "keep_worktree": True}
    assert _call(server, "relaypass_revert", {"job_id": "j"})["structuredContent"]
    assert calls["revert_job"] == {"job_id": "j", "reason": ""}
    assert _call(server, "relaypass_cancel", {"job_id": "j", "reason": "stale", "keep_worktree": True})["structuredContent"]
    assert calls["cancel_job"] == {"job_id": "j", "reason": "stale", "keep_worktree": True}


def test_accept_and_cancel_run_for_real_with_omitted_note_and_reason(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    _seed_job(store)
    server = RelaypassMcpServer(store)

    accepted = _call(server, "relaypass_accept", {"job_id": "job-seed-1"})["structuredContent"]
    assert accepted["state"] == "accepted"
    assert accepted["acceptance"]["note"] == ""
    cancelled = _call(server, "relaypass_cancel", {"job_id": "job-seed-1"})["structuredContent"]
    assert cancelled["state"] == "cancelled"
    assert cancelled["cancellation"]["reason"] == ""
    assert store.active_slots() == {}


def test_missing_or_invalid_arguments_fail_closed_as_tool_errors(tmp_path: Path):
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))

    def error(name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        result = _call(server, name, arguments)
        assert result["isError"] is True
        assert "structuredContent" not in result
        return json.loads(result["content"][0]["text"])["error"]

    missing = error("relaypass_apply", None)
    assert missing["code"] == "invalid_args"
    assert "job_id" in missing["message"]
    assert error("relaypass_apply", {"check_overlaps": True})["code"] == "invalid_args"
    assert error("relaypass_start", {"cwd": str(tmp_path), "brief": "b"})["code"] == "invalid_args"
    assert error("relaypass_status", {"job_id": "j", "surprise": 1})["code"] == "invalid_args"
    assert error("relaypass_start", {"cwd": str(tmp_path), "brief": "b", "backend": "fake", "timeout": "soon"})["code"] == "invalid_args"
    assert error("relaypass_start", {"cwd": str(tmp_path), "brief": "b", "backend": "fake", "timeout": 0})["code"] == "invalid_args"
    assert error("relaypass_start", {"cwd": str(tmp_path), "brief": "b", "backend": "fake", "role": "reviewer"})["code"] == "invalid_args"
    assert error("relaypass_probe", {"backends": "fake"})["code"] == "invalid_args"
    assert error("relaypass_probe", {"backends": [1]})["code"] == "invalid_args"
    assert error("relaypass_probe", {"use_cache": "yes"})["code"] == "invalid_args"

    with pytest.raises(mcp_server.RelayError, match="unknown_tool") as exc_info:
        mcp_tools.dispatch_tool_call(server.store, "relaypass_nothing", {})
    assert exc_info.value.code == "unknown_tool"


def test_relay_error_becomes_tool_error_without_crashing_the_server(tmp_path: Path):
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))

    result = _call(server, "relaypass_status", {"job_id": "job-missing"})
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"])["error"]["code"] == "job_not_found"

    result = _call(server, "relaypass_accept", {"job_id": "not a valid job id!"})
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"])["error"]["code"] == "invalid_job_id"

    assert server.handle_message(_request("ping", request_id=2))["result"] == {}


# ---- serve_stdio transport ----


def test_serve_stdio_newline_delimited_json_framing(capsys: pytest.CaptureFixture[str]):
    source = _ndjson(
        json.dumps(_request("initialize", {"protocolVersion": "2024-11-05"}, request_id=10)).encode("utf-8"),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode("utf-8"),
        b"",
        b"{not-json",
        json.dumps(_request("does/not/exist", request_id=11)).encode("utf-8"),
        json.dumps(_request("ping", request_id=12)).encode("utf-8"),
        json.dumps(_request("tools/call", {"name": "relaypass_jobs"}, request_id=13)).encode("utf-8"),
    )
    sink = io.BytesIO()

    assert serve_stdio(RelaypassMcpServer(), stdin=source, stdout=sink) == 0

    raw = sink.getvalue()
    assert raw.endswith(b"\n") and b"Content-Length" not in raw
    responses = _parse_ndjson(raw)
    assert [response["id"] for response in responses] == [10, None, 11, 12, 13]
    assert responses[0]["result"]["protocolVersion"] == "2024-11-05"
    assert responses[1]["error"]["code"] == -32700
    assert responses[2]["error"]["code"] == -32601
    assert responses[3]["result"] == {}
    assert responses[4]["result"]["isError"] is False
    assert capsys.readouterr().out == ""


def test_serve_stdio_content_length_framing_matches_utf8_byte_counts():
    bodies = [
        json.dumps(_request("initialize", request_id="framed")).encode("utf-8"),
        json.dumps(_request("tools/list", request_id=2)).encode("utf-8"),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}).encode("utf-8"),
        b"[[[broken",
    ]
    source = io.BytesIO(_header_frames(*bodies))
    sink = io.BytesIO()

    assert serve_stdio(RelaypassMcpServer(server_name="中继-测试"), stdin=source, stdout=sink) == 0

    raw = sink.getvalue()
    assert raw.startswith(b"Content-Length: ")
    responses = _parse_frames(raw)
    assert [response.get("id") for response in responses] == ["framed", 2, None]
    assert responses[0]["result"]["serverInfo"]["name"] == "中继-测试"
    assert len(responses[1]["result"]["tools"]) == 40
    assert responses[2]["error"]["code"] == -32700


def test_serve_stdio_replies_in_the_framing_each_message_arrived_in():
    ndjson_ping = json.dumps(_request("ping", request_id=1)).encode("utf-8") + b"\n"
    framed_ping = _header_frames(json.dumps(_request("ping", request_id=2)).encode("utf-8"))
    framed_bad = _header_frames(b"{oops")
    source = io.BytesIO(ndjson_ping + framed_ping + framed_bad)
    sink = io.BytesIO()

    assert serve_stdio(RelaypassMcpServer(), stdin=source, stdout=sink) == 0

    raw = sink.getvalue()
    first_line, _, rest = raw.partition(b"\n")
    assert json.loads(first_line) == {"jsonrpc": "2.0", "id": 1, "result": {}}
    responses = _parse_frames(rest)
    assert [response.get("id") for response in responses] == [2, None]
    assert responses[1]["error"]["code"] == -32700
    assert rest.startswith(b"Content-Length: ")


@pytest.mark.parametrize("frame", [b"Content-Length: abc\r\n\r\n", b"Content-Length: -1\r\n\r\n"])
def test_serve_stdio_rejects_unreadable_content_length_without_crashing(frame: bytes):
    source = io.BytesIO(frame + json.dumps(_request("ping", request_id=5)).encode("utf-8") + b"\n")
    sink = io.BytesIO()

    assert serve_stdio(RelaypassMcpServer(), stdin=source, stdout=sink) == 0

    parse_error, tail = _parse_one_frame(sink.getvalue())
    assert parse_error["id"] is None
    assert parse_error["error"]["code"] == -32700
    assert _parse_ndjson(tail) == [{"jsonrpc": "2.0", "id": 5, "result": {}}]


@pytest.mark.parametrize(
    "body",
    [
        b'{"jsonrpc": "2.0", "method": "ping"',
        b'{"jsonrpc": "2.0", "method": "ping", "id": 5}',
        b'{"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "relaypass_jobs"}, "id": 6}',
    ],
)
def test_serve_stdio_reports_truncated_header_frame_as_parse_error(body: bytes):
    # Even a syntactically complete request must never execute when its frame declares more bytes.
    source = io.BytesIO(b"Content-Length: 500\r\n\r\n" + body)
    sink = io.BytesIO()

    assert serve_stdio(RelaypassMcpServer(), stdin=source, stdout=sink) == 0

    responses = _parse_frames(sink.getvalue())
    assert len(responses) == 1
    assert responses[0]["id"] is None
    assert responses[0]["error"]["code"] == -32700


def test_serve_stdio_clean_eof_exits_zero():
    sink = io.BytesIO()
    assert serve_stdio(RelaypassMcpServer(), stdin=io.BytesIO(b""), stdout=sink) == 0
    assert serve_stdio(RelaypassMcpServer(), stdin=io.BytesIO(b"\n\n  \n"), stdout=sink) == 0
    assert sink.getvalue() == b""


def test_serve_stdio_keeps_stdout_pollution_off_the_transport_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    def leaky_status(store: JobStore, *, job_id: str) -> dict[str, Any]:
        print("noise from a tool")
        print("more noise")
        return {"job_id": job_id, "state": "done"}

    monkeypatch.setattr(mcp_tools, "show_status", leaky_status)
    source = _ndjson(
        json.dumps(_request("tools/call", {"name": "relaypass_status", "arguments": {"job_id": "j"}}, request_id=1)).encode("utf-8"),
        json.dumps(_request("ping", request_id=2)).encode("utf-8"),
    )
    sink = io.BytesIO()

    assert serve_stdio(RelaypassMcpServer(JobStore(tmp_path / "state")), stdin=source, stdout=sink) == 0

    responses = _parse_ndjson(sink.getvalue())
    assert [response["id"] for response in responses] == [1, 2]
    assert responses[0]["result"]["structuredContent"] == {"job_id": "j", "state": "done"}
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "noise from a tool" in captured.err
    assert "more noise" in captured.err


def test_serve_stdio_survives_unexpected_tool_exceptions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def broken_status(store: JobStore, *, job_id: str) -> dict[str, Any]:
        raise RuntimeError("job.json exploded")

    monkeypatch.setattr(mcp_tools, "show_status", broken_status)
    source = _ndjson(
        json.dumps(_request("tools/call", {"name": "relaypass_status", "arguments": {"job_id": "j"}}, request_id=21)).encode("utf-8"),
        json.dumps(_request("ping", request_id=22)).encode("utf-8"),
    )
    sink = io.BytesIO()

    assert serve_stdio(RelaypassMcpServer(JobStore(tmp_path / "state")), stdin=source, stdout=sink) == 0

    responses = _parse_ndjson(sink.getvalue())
    assert responses[0]["id"] == 21
    assert responses[0]["error"]["code"] == -32603
    assert responses[1] == {"jsonrpc": "2.0", "id": 22, "result": {}}


def test_instructions_and_decision_tool_schemas_cover_scoped_writeback():
    text = mcp_server.SERVER_INSTRUCTIONS
    for token in ("review_target", "scope_paths", "relaypass_post_message"):
        assert token in text
    assert "falling back to non-atomic relaypass_post_message" in text

    tools = {
        tool["name"]: tool
        for tool in RelaypassMcpServer().handle_message(_request("tools/list"))["result"]["tools"]
    }
    for name in ("relaypass_request_decision", "relaypass_submit_decision"):
        schema = tools[name]["inputSchema"]
        props = schema["properties"]
        assert props["review_target"]["type"] == "string"
        assert props["review_target"]["description"]
        assert props["scope_paths"]["type"] == "array"
        assert props["scope_paths"]["items"] == {"type": "string"}
        assert props["scope_paths"]["description"]
