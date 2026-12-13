"""Offline tests for the declarative flow MCP tool and checkpoint resources."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from relaypass.mcp_server import RelaypassMcpServer
from relaypass.store import JobStore

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_SPEC = ROOT / "examples" / "flow_pipeline.toml"


def _request(method: str, params: dict[str, Any], request_id: Any = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def _call_flow(
    server: RelaypassMcpServer, arguments: dict[str, Any]
) -> dict[str, Any]:
    response = server.handle_message(
        _request("tools/call", {"name": "relaypass_flow_run", "arguments": arguments})
    )
    assert response is not None and "error" not in response
    result = response["result"]
    text = json.loads(result["content"][0]["text"])
    if result["isError"]:
        assert set(text) == {"error"}
        assert "structuredContent" not in result
    else:
        assert text == result["structuredContent"]
    return result


def _init_repo(repo: Path) -> None:
    repo.mkdir()
    commands = (
        ("init",),
        ("config", "user.email", "test@example.com"),
        ("config", "user.name", "Test User"),
    )
    for args in commands:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "README.txt").write_text("offline flow fixture\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)


def test_flow_run_dry_run_returns_layers_and_mermaid_without_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unexpected_flow(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("dry run must not open a flow or invoke a backend")

    monkeypatch.setattr("relaypass.flow_spec.flow", unexpected_flow)
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))

    result = _call_flow(server, {"spec_path": str(EXAMPLE_SPEC), "cwd": str(tmp_path), "dry_run": True})

    assert result["isError"] is False
    payload = result["structuredContent"]
    assert payload["dry_run"] is True
    assert payload["layers"] == [["architecture", "risks"], ["report"]]
    assert payload["mermaid"].startswith("flowchart TD\n")
    assert capsys.readouterr().out == ""


def test_flow_run_persists_checkpoint_discoverable_as_resource(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.delenv("RELAYPASS_FAKE_SCRIPT", raising=False)
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))

    result = _call_flow(
        server,
        {
            "spec_path": str(EXAMPLE_SPEC),
            "cwd": str(repo),
            "flow_id": "mcp-flow",
            "max_workers": 2,
        },
    )

    assert result["isError"] is False
    assert result["structuredContent"]["ok"] is True
    assert result["structuredContent"]["flow_id"] == "mcp-flow"
    listed = server.handle_message(_request("resources/list", {}))
    assert listed is not None
    flow_resources = [
        resource for resource in listed["result"]["resources"]
        if resource["uri"].startswith("relaypass://flow/")
    ]
    assert flow_resources == [
        {"uri": "relaypass://flow/mcp-flow", "name": "flow:mcp-flow", "mimeType": "application/json"}
    ]

    read = server.handle_message(
        _request("resources/read", {"uri": "relaypass://flow/mcp-flow"})
    )
    assert read is not None and "error" not in read
    content = read["result"]["contents"][0]
    assert content["mimeType"] == "application/json"
    checkpoint = json.loads(content["text"])
    assert checkpoint["flow_id"] == "mcp-flow"
    assert 'resume_from="mcp-flow"' in checkpoint["resume_hint"]


@pytest.mark.parametrize("uri", ["relaypass://flow/../etc", "relaypass://flow/missing"])
def test_flow_resource_invalid_or_missing_uri_returns_invalid_params(
    tmp_path: Path, uri: str
) -> None:
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))

    response = server.handle_message(_request("resources/read", {"uri": uri}, request_id=8))

    assert response is not None
    assert response["id"] == 8
    assert response["error"]["code"] == -32602


def test_flow_run_missing_spec_file_returns_flow_spec_invalid(tmp_path: Path) -> None:
    server = RelaypassMcpServer(JobStore(tmp_path / "state"))

    result = _call_flow(
        server,
        {"spec_path": str(tmp_path / "missing.toml"), "cwd": str(tmp_path)},
    )

    assert result["isError"] is True
    assert "structuredContent" not in result
    assert json.loads(result["content"][0]["text"])["error"]["code"] == "flow_spec_invalid"
