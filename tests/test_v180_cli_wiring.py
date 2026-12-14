"""Integration and CLI wiring tests for relaypass v1.8.0 remote MCP & reconciliation."""

from __future__ import annotations

import http.client
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from relaypass import __version__, doctor, mcp_repo_tools
from relaypass.cli import build_parser
from relaypass.core import RelayError
from relaypass.doctor import run_doctor
from relaypass.mcp_http import McpHttpConfig, create_mcp_http_server, run_mcp_command
from relaypass.mcp_policy import build_mcp_policy
from relaypass.mcp_server import RelaypassMcpServer
from relaypass.store import JobStore


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for args in (("init",), ("config", "user.email", "t@example.com"), ("config", "user.name", "T")):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "hello.txt").write_text("line1\nline2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


def test_version_and_mcp_cli_parser_flags(tmp_path: Path):
    assert tuple(int(part) for part in __version__.split(".")[:3]) >= (1, 8, 0)
    root = tmp_path / "proj"
    root.mkdir()
    parser = build_parser()
    args = parser.parse_args(
        [
            "mcp",
            "--transport",
            "http",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--path",
            "/custom-mcp",
            "--token-env",
            "RELAYPASS_TEST_TOKEN",
            "--allowed-root",
            str(root),
            "--allowed-backend",
            "fake",
            "--require-worktree",
            "--read-only",
            "--disable-verify-cmds",
            "--verify-cmd-allow",
            "pytest -q",
            "--allowed-origin",
            "https://example.test",
        ]
    )
    assert args.transport == "http"
    assert args.port == 0
    assert args.path == "/custom-mcp"
    assert args.token_env == "RELAYPASS_TEST_TOKEN"
    assert args.allowed_roots == [root]
    assert args.allowed_backends == ["fake"]
    assert args.require_worktree is True
    assert args.read_only is True
    assert args.disable_verify_cmds is True
    assert args.verify_cmd_allowlist == ["pytest -q"]
    assert args.allowed_origins == ["https://example.test"]


def test_run_mcp_command_token_validation_and_http_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "proj"
    root.mkdir()
    store = JobStore(tmp_path / "state")
    parser = build_parser()

    with pytest.raises(RelayError) as exc_conflict:
        args = parser.parse_args(["mcp", "--transport", "http", "--token", "a", "--token-env", "B"])
        run_mcp_command(args, store)
    assert exc_conflict.value.code == "conflicting_args"

    monkeypatch.delenv("MISSING_MCP_TOKEN", raising=False)
    with pytest.raises(RelayError) as exc_missing:
        args = parser.parse_args(["mcp", "--transport", "http", "--token-env", "MISSING_MCP_TOKEN"])
        run_mcp_command(args, store)
    assert exc_missing.value.code == "invalid_args"

    captured: dict[str, Any] = {}

    def fake_serve_http(server: RelaypassMcpServer, config: McpHttpConfig) -> int:
        captured["policy"] = server.policy
        captured["config"] = config
        return 0

    import relaypass.mcp_http as mcp_http

    monkeypatch.setattr(mcp_http, "serve_http", fake_serve_http)
    monkeypatch.setenv("RELAYPASS_TEST_TOKEN", "secret-token-xyz")
    args = parser.parse_args(
        [
            "mcp",
            "--transport",
            "http",
            "--port",
            "0",
            "--token-env",
            "RELAYPASS_TEST_TOKEN",
            "--allowed-roots",
            str(root),
            "--require-worktree",
            "--disable-verify-cmds",
        ]
    )
    assert run_mcp_command(args, store) == 0
    assert captured["config"].bearer_token == "secret-token-xyz"
    assert captured["policy"] is not None
    assert captured["policy"].allowed_roots == (root.resolve(),)
    assert captured["policy"].require_worktree is True
    assert captured["policy"].disable_verify_cmds is True


def test_http_mcp_end_to_end_policy_repo_tools_and_async_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "allowed_repo"
    outside = tmp_path / "outside_repo"
    outside.mkdir()
    (outside / "secret.txt").write_text("nope\n", encoding="utf-8")
    _init_git_repo(repo)
    (repo / "hello.txt").write_text("line1\nline2-edited\n", encoding="utf-8")

    store = JobStore(tmp_path / "state")
    # Seed one in-root job and one out-of-root job to test resource filtering.
    store.create_job(
        {
            "job_id": "job-in-root",
            "state": "done",
            "cwd": str(repo),
            "source_cwd": str(repo),
            "backend": "fake",
            "created_at": "2026-12-14T00:00:00+00:00",
            "updated_at": "2026-12-14T00:00:00+00:00",
        }
    )
    store.create_job(
        {
            "job_id": "job-out-root",
            "state": "done",
            "cwd": str(outside),
            "source_cwd": str(outside),
            "backend": "fake",
            "created_at": "2026-12-14T00:00:00+00:00",
            "updated_at": "2026-12-14T00:00:00+00:00",
        }
    )

    # Run from an unrelated cwd so relative path resolution against args["cwd"] is exercised!
    monkeypatch.chdir(outside)
    policy = build_mcp_policy(
        allowed_roots=[repo],
        allowed_backends=["fake"],
        disable_verify_cmds=True,
    )
    mcp = RelaypassMcpServer(store, policy=policy)
    http_srv = create_mcp_http_server(
        mcp, McpHttpConfig(host="127.0.0.1", port=0, bearer_token="tok-v180")
    )
    thread = threading.Thread(target=http_srv.serve_forever, daemon=True)
    thread.start()
    try:
        auth = {"Authorization": "Bearer tok-v180", "Content-Type": "application/json"}

        # Non-ASCII Bearer token cleanly returns 401 (never crashes handler).
        status, _, _ = _http_req(
            http_srv.port,
            "POST",
            "/mcp",
            body=b'{"jsonrpc":"2.0","id":0,"method":"ping"}',
            headers={"Authorization": "Bearer \u00e9tok", "Content-Type": "application/json"},
        )
        assert status == 401

        # GET /mcp requires auth before 405.
        status, _, _ = _http_req(http_srv.port, "GET", "/mcp")
        assert status == 401
        status, hdrs, _ = _http_req(http_srv.port, "GET", "/mcp", headers={"Authorization": "Bearer tok-v180"})
        assert status == 405
        assert "POST" in hdrs.get("allow", "")

        # Initialize session.
        status, hdrs, raw = _http_req(
            http_srv.port,
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode("utf-8"),
            headers=auth,
        )
        assert status == 200
        session_id = hdrs["mcp-session-id"]
        authed = {**auth, "Mcp-Session-Id": session_id}

        # resources/list only exposes in-root job; reading out-of-root fails closed.
        status, _, raw = _http_req(
            http_srv.port,
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "resources/list"}).encode("utf-8"),
            headers=authed,
        )
        assert status == 200
        uris = [r["uri"] for r in json.loads(raw)["result"]["resources"]]
        assert "relaypass://job/job-in-root" in uris
        assert "relaypass://job/job-out-root" not in uris

        status, _, raw = _http_req(
            http_srv.port,
            "POST",
            "/mcp",
            body=json.dumps(
                {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "relaypass://job/job-out-root"}}
            ).encode("utf-8"),
            headers=authed,
        )
        assert status == 200
        assert "error" in json.loads(raw)

        # repo_read with relative path inside allowed repo succeeds despite chdir(outside).
        status, _, raw = _http_req(
            http_srv.port,
            "POST",
            "/mcp",
            body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "relaypass_repo_read",
                        "arguments": {"cwd": str(repo), "path": "hello.txt", "start_line": 1, "end_line": 2},
                    },
                }
            ).encode("utf-8"),
            headers=authed,
        )
        assert status == 200
        res = json.loads(raw)["result"]
        assert res["isError"] is False
        assert "line2-edited" in res["structuredContent"]["content"]

        # repo_status + repo_diff + stats + validate over HTTP MCP.
        for req_id, tool_name, tool_args in (
            (5, "relaypass_repo_status", {"cwd": str(repo)}),
            (6, "relaypass_repo_diff", {"cwd": str(repo)}),
            (7, "relaypass_stats", {}),
        ):
            status, _, raw = _http_req(
                http_srv.port,
                "POST",
                "/mcp",
                body=json.dumps(
                    {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": tool_name, "arguments": tool_args}}
                ).encode("utf-8"),
                headers=authed,
            )
            assert status == 200
            assert json.loads(raw)["result"]["isError"] is False

        # Async dispatch + wait using fake backend in readonly mode.
        status, _, raw = _http_req(
            http_srv.port,
            "POST",
            "/mcp",
            body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {
                        "name": "relaypass_dispatch",
                        "arguments": {
                            "tool": "relaypass_start",
                            "arguments": {"cwd": str(repo), "brief": "say hi", "backend": "fake", "role": "readonly"},
                        },
                    },
                }
            ).encode("utf-8"),
            headers=authed,
        )
        assert status == 200
        dispatch_res = json.loads(raw)["result"]
        assert dispatch_res["isError"] is False
        task_id = dispatch_res["structuredContent"]["task_id"]

        done_payload: dict[str, Any] = {}
        cursor = 0
        for step in range(10):
            status, _, raw = _http_req(
                http_srv.port,
                "POST",
                "/mcp",
                body=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 20 + step,
                        "method": "tools/call",
                        "params": {
                            "name": "relaypass_wait",
                            "arguments": {"task_id": task_id, "cursor": cursor, "max_wait_seconds": 5},
                        },
                    }
                ).encode("utf-8"),
                headers=authed,
            )
            assert status == 200
            wait_res = json.loads(raw)["result"]
            assert wait_res["isError"] is False
            done_payload = wait_res["structuredContent"]
            cursor = done_payload["next_cursor"]
            if done_payload["done"]:
                break
        assert done_payload["done"] is True
        assert done_payload["status"] == "completed"

        # DELETE session returns 204 without Content-Length.
        status, hdrs, _ = _http_req(
            http_srv.port,
            "DELETE",
            "/mcp",
            headers={"Authorization": "Bearer tok-v180", "Mcp-Session-Id": session_id},
        )
        assert status == 204
        assert "content-length" not in hdrs
    finally:
        http_srv.stop()
        thread.join(timeout=3)


def test_doctor_detects_and_fixes_stale_running_jobs_and_audits_mcp_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    store = JobStore(tmp_path / "state")
    store.create_job(
        {
            "job_id": "job-stale-1",
            "state": "running",
            "cwd": str(repo),
            "backend": "fake",
            "runner_pid": 999_999_999,
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
    )
    monkeypatch.setattr(
        doctor,
        "probe_backends",
        lambda names=None, binaries=None: {"backends": {"fake": {"backend": "fake", "available": True}}},
    )

    policy = build_mcp_policy(allowed_roots=[repo], disable_verify_cmds=True)
    report_before = run_doctor(store, cwd=repo, backends=["fake"], mcp_policy=policy)
    assert report_before["state"]["stale_running_count"] == 1
    assert any(c["name"] == "stale_running_jobs" and c["status"] == "warn" for c in report_before["checks"])
    assert report_before["mcp_policy_audit"]["status"] == "pass"

    report_fixed = run_doctor(store, cwd=repo, backends=["fake"], fix=True, mcp_policy=policy)
    assert report_fixed["state"]["stale_running_count"] == 0
    assert store.load_job("job-stale-1")["state"] == "aborted"
    assert any(item["action"] == "reconcile_stale_jobs" for item in report_fixed["remediation"]["applied"])


def test_repo_read_rejects_oversized_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "big.txt").write_text("x" * 200, encoding="utf-8")
    monkeypatch.setattr(mcp_repo_tools, "MAX_READ_FILE_BYTES", 100)
    with pytest.raises(RelayError) as exc:
        mcp_repo_tools.repo_read(tmp_path, path="big.txt")
    assert exc.value.code == "file_too_large"


def test_mcp_dispatch_exposes_idempotency_key_and_deduplicates_tools_call(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    store = JobStore(tmp_path / "state")
    policy = build_mcp_policy(
        allowed_roots=[repo], allowed_backends=["fake"], disable_verify_cmds=True
    )
    server = RelaypassMcpServer(store, policy=policy)

    listed = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert listed is not None
    tools = {tool["name"]: tool for tool in listed["result"]["tools"]}
    schema = tools["relaypass_dispatch"]["inputSchema"]
    prop = schema["properties"]["idempotency_key"]
    assert prop["type"] == "string"
    assert prop["minLength"] == 1
    assert prop["maxLength"] == 128
    assert "idempotency_key" not in schema.get("required", [])

    def call_dispatch(req_id: int) -> dict[str, Any]:
        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {
                    "name": "relaypass_dispatch",
                    "arguments": {
                        "tool": "relaypass_start",
                        "arguments": {
                            "cwd": str(repo),
                            "brief": "idempotent mcp work",
                            "backend": "fake",
                            "role": "readonly",
                        },
                        "idempotency_key": "mcp-idem-key-1",
                    },
                },
            }
        )
        assert response is not None
        return response["result"]

    first = call_dispatch(2)
    assert first["isError"] is False
    first_payload = first["structuredContent"]
    assert first_payload["deduplicated"] is False
    assert first_payload["idempotency_key"] == "mcp-idem-key-1"
    task_id = first_payload["task_id"]

    second = call_dispatch(3)
    assert second["isError"] is False
    second_payload = second["structuredContent"]
    assert second_payload["deduplicated"] is True
    assert second_payload["task_id"] == task_id
    assert second_payload["idempotency_key"] == "mcp-idem-key-1"

    done_payload: dict[str, Any] = {}
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "relaypass_wait",
                    "arguments": {"task_id": task_id, "max_wait_seconds": 1},
                },
            }
        )
        assert response is not None
        done_payload = response["result"]["structuredContent"]
        if done_payload["done"]:
            break
    assert done_payload["done"] is True
    assert done_payload["status"] == "completed"
