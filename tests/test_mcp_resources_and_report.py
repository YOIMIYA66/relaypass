"""Offline tests for MCP job resources and inline audit reports."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from relaypass import mcp_server
from relaypass.mcp_server import RelaypassMcpServer
from relaypass.store import JobStore


@pytest.fixture(autouse=True)
def _isolated_default_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "JobStore", lambda: JobStore(tmp_path / "default-state"))


def _request(method: str, params: dict[str, Any] | None = None, request_id: Any = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "id": request_id}
    if params is not None:
        message["params"] = params
    return message


def _write_job(
    store: JobStore,
    job_id: str = "job-report-1",
    *,
    updated_at: str = "2026-01-02T00:00:00+00:00",
) -> dict[str, Any]:
    job = {
        "job_id": job_id,
        "state": "completed",
        "cwd": str(store.root),
        "role": "worker",
        "backend": "fake",
        "model": "fake-model",
        "effort": None,
        "brief": "Audit the persisted job",
        "touched_files": ["src/example.py"],
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": updated_at,
        "rounds": [],
    }
    path = store.job_file(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(job), encoding="utf-8")
    return job


def _call_tool(server: RelaypassMcpServer, arguments: dict[str, Any]) -> dict[str, Any]:
    response = server.handle_message(
        _request("tools/call", {"name": "relaypass_report", "arguments": arguments})
    )
    assert response is not None and "error" not in response
    result = response["result"]
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return result["structuredContent"]


def test_tools_list_declares_relaypass_report_schema():
    response = RelaypassMcpServer().handle_message(_request("tools/list"))
    tools = response["result"]["tools"]
    report = next(tool for tool in tools if tool["name"] == "relaypass_report")
    assert report["inputSchema"]["required"] == ["job_id"]
    properties = report["inputSchema"]["properties"]
    assert properties["format"]["enum"] == ["markdown", "html"]
    assert properties["format"]["default"] == "markdown"
    assert properties["include_patch"]["default"] is True
    assert properties["max_patch_bytes"] == {
        "type": "integer",
        "description": "Maximum patch bytes to include.",
        "default": 200000,
        "minimum": 1,
    }


def test_report_tool_reads_hand_written_job_and_returns_inline_content(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    _write_job(store)
    (store.job_dir("job-report-1") / "changes.patch").write_text(
        "diff --git a/src/example.py b/src/example.py\n", encoding="utf-8"
    )
    server = RelaypassMcpServer(store)

    markdown = _call_tool(server, {"job_id": "job-report-1"})
    assert markdown["job_id"] == "job-report-1"
    assert markdown["format"] == "markdown"
    assert markdown["output_path"] is None
    assert markdown["summary"]["patch_included"] is True
    assert "# relaypass audit report — job-report-1" in markdown["content"]
    assert "diff --git a/src/example.py" in markdown["content"]
    assert markdown["bytes"] == len(markdown["content"].encode("utf-8"))

    html = _call_tool(
        server,
        {"job_id": "job-report-1", "format": "html", "include_patch": False, "max_patch_bytes": 1},
    )
    assert html["format"] == "html"
    assert html["output_path"] is None
    assert html["summary"]["patch_included"] is False
    assert html["content"].startswith("<!doctype html>")
    assert "Changes Patch" not in html["content"]


def test_initialize_advertises_tools_and_resources():
    response = RelaypassMcpServer().handle_message(_request("initialize"))
    assert response["result"]["capabilities"] == {
        "tools": {"listChanged": False},
        "resources": {"listChanged": False, "subscribe": False},
        "prompts": {"listChanged": False},
    }


def test_resources_list_and_read_persisted_job_and_report(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    _write_job(store, "job-old", updated_at="2026-01-01T00:00:00+00:00")
    new_job = _write_job(store, "job-new", updated_at="2026-01-03T00:00:00+00:00")
    server = RelaypassMcpServer(store)

    listed = server.handle_message(_request("resources/list"))
    assert listed["result"] == {
        "resources": [
            {"uri": "relaypass://job/job-new", "name": "job-new", "mimeType": "application/json"},
            {"uri": "relaypass://job/job-old", "name": "job-old", "mimeType": "application/json"},
        ]
    }

    read = server.handle_message(_request("resources/read", {"uri": "relaypass://job/job-new"}))
    contents = read["result"]["contents"]
    assert contents[0]["uri"] == "relaypass://job/job-new"
    assert contents[0]["mimeType"] == "application/json"
    assert json.loads(contents[0]["text"]) == new_job

    report = server.handle_message(_request("resources/read", {"uri": "relaypass://job/job-new/report"}))
    report_content = report["result"]["contents"][0]
    assert report_content["uri"] == "relaypass://job/job-new/report"
    assert report_content["mimeType"] == "text/markdown"
    assert report_content["text"].startswith("# relaypass audit report — job-new\n")


def test_resources_list_returns_at_most_fifty_recent_jobs(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    for index in range(52):
        _write_job(store, f"job-{index:02d}", updated_at=f"2026-01-01T00:00:{index:02d}+00:00")
    response = RelaypassMcpServer(store).handle_message(_request("resources/list"))
    resources = response["result"]["resources"]
    assert len(resources) == 50
    assert resources[0]["uri"] == "relaypass://job/job-51"
    assert resources[-1]["uri"] == "relaypass://job/job-02"


@pytest.mark.parametrize(
    "uri",
    [
        "relaypass://job/../x",
        "relaypass://job/%2e%2e/x",
        "relaypass://job/job-1/other",
        "relaypass://job/",
        "https://example.invalid/job/job-1",
    ],
)
def test_resources_read_rejects_invalid_or_traversal_uris(tmp_path: Path, uri: str):
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))
    response = server.handle_message(_request("resources/read", {"uri": uri}, request_id=9))
    assert response["id"] == 9
    assert response["error"]["code"] == -32602
    assert "Invalid resource URI" in response["error"]["message"]


@pytest.mark.parametrize("uri", ["relaypass://job/job-missing", "relaypass://job/job-missing/report"])
def test_resources_read_reports_missing_job_as_invalid_params(tmp_path: Path, uri: str):
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))
    response = server.handle_message(_request("resources/read", {"uri": uri}))
    assert response["error"]["code"] == -32602
    assert "not found" in response["error"]["message"]


def test_resources_read_requires_string_uri():
    response = RelaypassMcpServer().handle_message(_request("resources/read", {"uri": 7}))
    assert response["error"]["code"] == -32602
    assert "'uri' must be a string" in response["error"]["message"]
