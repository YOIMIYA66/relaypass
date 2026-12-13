"""Offline tests for MCP resource templates, workflow prompts, and progress notifications."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from relaypass import mcp_server
from relaypass.mcp_server import RelaypassMcpServer, serve_stdio
from relaypass.store import JobStore


@pytest.fixture(autouse=True)
def _isolated_default_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "JobStore", lambda: JobStore(tmp_path / "default-state"))


def _request(method: str, params: dict[str, Any] | None = None, request_id: Any = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "id": request_id}
    if params is not None:
        message["params"] = params
    return message


def _header_frame(body: bytes) -> bytes:
    return b"Content-Length: %d\r\n\r\n%s" % (len(body), body)


def _parse_frames(data: bytes) -> list[dict[str, Any]]:
    messages = []
    while data:
        head, separator, rest = data.partition(b"\r\n\r\n")
        assert separator and head.startswith(b"Content-Length: ")
        length = int(head.split(b":", 1)[1])
        messages.append(json.loads(rest[:length].decode("utf-8")))
        data = rest[length:]
    return messages


def _parse_ndjson(data: bytes) -> list[dict[str, Any]]:
    assert b"Content-Length" not in data
    return [json.loads(line) for line in data.decode("utf-8").splitlines() if line]


def _run_stdio(request: dict[str, Any], *, framed: bool, server: RelaypassMcpServer) -> list[dict[str, Any]]:
    body = json.dumps(request).encode("utf-8")
    source = io.BytesIO(_header_frame(body) if framed else body + b"\n")
    sink = io.BytesIO()
    assert serve_stdio(server, stdin=source, stdout=sink) == 0
    return _parse_frames(sink.getvalue()) if framed else _parse_ndjson(sink.getvalue())


def test_initialize_advertises_tools_resources_and_prompts():
    capabilities = RelaypassMcpServer().handle_message(_request("initialize"))["result"]["capabilities"]
    assert capabilities == {
        "tools": {"listChanged": False},
        "resources": {"listChanged": False, "subscribe": False},
        "prompts": {"listChanged": False},
    }


def test_resource_templates_list_returns_job_and_report_templates():
    response = RelaypassMcpServer().handle_message(_request("resources/templates/list"))
    assert response["result"] == {
        "resourceTemplates": [
            {
                "uriTemplate": "relaypass://job/{job_id}",
                "name": "job",
                "description": "Persisted relaypass job JSON record",
                "mimeType": "application/json",
            },
            {
                "uriTemplate": "relaypass://job/{job_id}/report",
                "name": "job_report",
                "description": "Standalone Markdown audit report for a persisted job",
                "mimeType": "text/markdown",
            },
            {
                "uriTemplate": "relaypass://flow/{flow_id}",
                "name": "flow",
                "description": "Persisted relaypass flow checkpoint JSON with resume hint",
                "mimeType": "application/json",
            },
        ]
    }


def test_prompts_list_declares_all_three_valid_schemas():
    prompts = RelaypassMcpServer().handle_message(_request("prompts/list"))["result"]["prompts"]
    assert {prompt["name"] for prompt in prompts} == {
        "delegate-with-gates",
        "independent-code-review",
        "parallel-worktree-compare",
    }
    assert len(prompts) == 3
    for prompt in prompts:
        assert isinstance(prompt["description"], str) and prompt["description"]
        names = set()
        for argument in prompt["arguments"]:
            assert argument["description"]
            assert isinstance(argument["required"], bool)
            names.add(argument["name"])
        assert len(names) == len(prompt["arguments"])


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        (
            "delegate-with-gates",
            {"cwd": "/repo", "backend": "backend-a", "task": "Fix parser", "allow": "src/**", "verify_cmd": "pytest -q"},
            ["relaypass_cycle", "relaypass_start", "src/**", "pytest -q", "relaypass_accept", "<model>"],
        ),
        (
            "independent-code-review",
            {"job_id": "job-123", "reviewer_backend": "backend-b"},
            ["zero-context", "read-only", "relaypass_review", "relaypass://job/job-123/report", "<model>"],
        ),
        (
            "parallel-worktree-compare",
            {"cwd": "/repo", "task": "Fix parser", "backends": "backend-a, backend-b"},
            ["worktree=True", "check_overlaps=True", "backend-a, backend-b", "relaypass://job/<job_id>/report", "<model>"],
        ),
    ],
)
def test_prompts_get_renders_each_workflow(name: str, arguments: dict[str, str], expected: list[str]):
    response = RelaypassMcpServer().handle_message(_request("prompts/get", {"name": name, "arguments": arguments}))
    result = response["result"]
    assert result["description"]
    assert len(result["messages"]) == 1
    message = result["messages"][0]
    assert message["role"] == "user"
    assert message["content"]["type"] == "text"
    for text in expected:
        assert text in message["content"]["text"]


@pytest.mark.parametrize(
    ("params", "error_code"),
    [
        ({"name": "not-a-prompt", "arguments": {}}, "unknown_prompt"),
        ({"name": "delegate-with-gates", "arguments": {"cwd": "/repo", "backend": "backend-a"}}, "invalid_args"),
        (
            {
                "name": "independent-code-review",
                "arguments": {"job_id": "job-123", "reviewer_backend": 7},
            },
            "invalid_args",
        ),
    ],
)
def test_prompts_get_rejects_unknown_missing_and_non_string_arguments(params: dict[str, Any], error_code: str):
    response = RelaypassMcpServer().handle_message(_request("prompts/get", params))
    assert response["error"]["code"] == -32602
    assert response["error"]["data"]["code"] == error_code


@pytest.mark.parametrize("framed", [False, True])
@pytest.mark.parametrize("token", ["tok-1", 42])
def test_progress_precedes_final_response_in_matching_stdio_framing(tmp_path: Path, framed: bool, token: str | int):
    request = _request(
        "tools/call",
        {"name": "relaypass_jobs", "_meta": {"progressToken": token}},
        request_id=9,
    )
    messages = _run_stdio(request, framed=framed, server=RelaypassMcpServer(JobStore(tmp_path / "state")))
    assert len(messages) == 3
    start, complete, response = messages
    assert start == {
        "jsonrpc": "2.0",
        "method": "notifications/progress",
        "params": {"progressToken": token, "progress": 0, "total": 100, "message": "Starting relaypass_jobs"},
    }
    assert complete == {
        "jsonrpc": "2.0",
        "method": "notifications/progress",
        "params": {"progressToken": token, "progress": 100, "total": 100, "message": "Completed relaypass_jobs"},
    }
    assert response["id"] == 9
    assert response["result"]["isError"] is False


def test_progress_reports_failed_tool_before_error_result(tmp_path: Path):
    request = _request(
        "tools/call",
        {
            "name": "relaypass_status",
            "arguments": {"job_id": "job-missing"},
            "_meta": {"progressToken": "tok-1"},
        },
        request_id=10,
    )
    messages = _run_stdio(request, framed=False, server=RelaypassMcpServer(JobStore(tmp_path / "state")))
    assert len(messages) == 3
    assert messages[0]["params"]["progress"] == 0
    assert messages[1]["params"] == {
        "progressToken": "tok-1",
        "progress": 100,
        "total": 100,
        "message": "Failed relaypass_status",
    }
    assert messages[2]["id"] == 10
    assert messages[2]["result"]["isError"] is True


@pytest.mark.parametrize("metadata", [None, {}, {"progressToken": ""}, {"progressToken": True}, {"progressToken": 1.5}, "bad"])
def test_no_progress_is_emitted_without_a_valid_token(tmp_path: Path, metadata: Any):
    params: dict[str, Any] = {"name": "relaypass_jobs"}
    if metadata is not None:
        params["_meta"] = metadata
    request = _request("tools/call", params, request_id=11)
    messages = _run_stdio(request, framed=False, server=RelaypassMcpServer(JobStore(tmp_path / "state")))
    assert len(messages) == 1
    assert messages[0]["id"] == 11
    assert messages[0]["result"]["isError"] is False
