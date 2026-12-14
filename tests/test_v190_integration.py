"""v1.9.0 end-to-end integration tests: two-client HTTP+stdio DoD loop, approval gate, CLI & watch wiring."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path
from typing import Any

from relaypass import cli
from relaypass.core import utc_now
from relaypass.hub_store import HubStore
from relaypass.mcp_http import McpHttpConfig, create_mcp_http_server
from relaypass.mcp_policy import build_mcp_policy
from relaypass.mcp_server import RelaypassMcpServer
from relaypass.store import JobStore


def _http_mcp_call(
    url: str,
    token: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    session_id: str | None = None,
    request_id: int = 1,
) -> tuple[dict[str, Any], str | None]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:
        new_sid = resp.headers.get("Mcp-Session-Id") or session_id
        return json.loads(resp.read().decode("utf-8")), new_sid


def _tool_payload(response: dict[str, Any]) -> dict[str, Any]:
    assert "error" not in response, response
    result = response["result"]
    assert result["isError"] is False, result
    return dict(result["structuredContent"])


def test_v190_dod_two_client_http_and_stdio_full_collaboration_loop(tmp_path: Path, capsys: Any) -> None:
    """Two distinct clients (remote Streamable HTTP + local stdio) share one state dir through the full v1.9.0 loop."""
    repo = tmp_path / "repo"
    repo.mkdir()
    state_dir = tmp_path / "state"
    store = JobStore(state_dir)

    # Local CLI/IDE stdio MCP client (trusted local host)
    local_server = RelaypassMcpServer(store)

    # Remote Web MCP client behind Streamable HTTP + allowed_root + require_approval
    remote_policy = build_mcp_policy(allowed_roots=[repo], require_approval=True)
    remote_mcp = RelaypassMcpServer(store, policy=remote_policy)
    token = "test-v190-bearer-token-0123456789"
    http_server = create_mcp_http_server(
        remote_mcp, McpHttpConfig(host="127.0.0.1", port=0, bearer_token=token)
    )
    thread = threading.Thread(target=http_server.serve_forever, daemon=True)
    thread.start()
    try:
        init_resp, sid = _http_mcp_call(
            http_server.url,
            token,
            "initialize",
            {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "remote-web", "version": "1"}},
        )
        assert init_resp["result"]["protocolVersion"] == "2025-03-26"
        assert sid

        # 1. Local client creates a collaboration thread and seeds an execution job with a patch containing a secret.
        job_id = "job-v190-dod"
        store.create_job(
            {
                "job_id": job_id,
                "state": "awaiting_review",
                "backend": "fake",
                "cwd": str(repo),
                "source_cwd": str(repo),
                "created_at": utc_now(),
                "updated_at": utc_now(),
                "rounds": [{"round_index": 1, "kind": "worker"}],
            }
        )
        fake_secret = "ghp_" + "A" * 36
        (store.job_dir(job_id) / "changes.patch").write_text(
            f"diff --git a/app.py b/app.py\n+TOKEN = '{fake_secret}'\n", encoding="utf-8"
        )

        created = _tool_payload(
            local_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "relaypass_thread_create",
                        "arguments": {
                            "title": "Add auth middleware",
                            "goal": "Implement token validation safely",
                            "cwd": str(repo),
                            "job_id": job_id,
                            "created_by": "local-ide",
                        },
                    },
                }
            )
            or {}
        )
        thread_id = created["thread_id"]
        assert created["state"] == "open"

        # 2. Local client requests an architecture decision with automatic redacted context packet.
        dec = _tool_payload(
            local_server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "relaypass_request_decision",
                        "arguments": {
                            "thread_id": thread_id,
                            "question": "Should auth tokens use constant-time comparison?",
                            "requested_by": "local-ide",
                            "options": ["hmac.compare_digest", "plain =="],
                            "auto_context": True,
                        },
                    },
                }
            )
            or {}
        )
        assert dec["status"] == "pending"
        assert fake_secret not in dec["diff_excerpt"]
        assert "[REDACTED:" in dec["diff_excerpt"]
        assert dec["handoff_prompt"].startswith("Process pending relaypass decision ")

        # 3. Remote HTTP architect inspects thread (sees both collab & exec states) and submits decision + must_preserve.
        t_resp, sid = _http_mcp_call(
            http_server.url,
            token,
            "tools/call",
            {"name": "relaypass_thread_get", "arguments": {"thread_id": thread_id}},
            session_id=sid,
            request_id=2,
        )
        t_view = _tool_payload(t_resp)
        assert t_view["state"] == "waiting_decision"
        assert t_view["exec_state"] == "awaiting_review"
        assert t_view["pending_decisions"] == 1
        assert [item["decision_id"] for item in t_view["decisions"]] == [dec["decision_id"]]
        assert t_view["decisions"][0]["question"] == "Should auth tokens use constant-time comparison?"
        assert t_view["decisions"][0]["options"] == ["hmac.compare_digest", "plain =="]
        assert t_view["decisions"][0]["context_packet"]
        assert t_view["decisions"][0]["status"] == "pending"

        d_resp, sid = _http_mcp_call(
            http_server.url,
            token,
            "tools/call",
            {"name": "relaypass_decisions", "arguments": {"decision_id": dec["decision_id"]}},
            session_id=sid,
            request_id=20,
        )
        d_view = _tool_payload(d_resp)
        assert d_view["decision"]["decision_id"] == dec["decision_id"]
        assert d_view["decision"]["status"] == "pending"
        assert d_view["decision"]["question"] == "Should auth tokens use constant-time comparison?"
        assert d_view["decision"]["context_packet"]
        assert d_view["decision"]["diff_excerpt"]

        pending_resp, sid = _http_mcp_call(
            http_server.url,
            token,
            "tools/call",
            {
                "name": "relaypass_decisions",
                "arguments": {"thread_id": thread_id, "status": "pending"},
            },
            session_id=sid,
            request_id=21,
        )
        pending_view = _tool_payload(pending_resp)
        assert pending_view["count"] == 1
        assert pending_view["decisions"][0]["decision_id"] == dec["decision_id"]

        s_resp, sid = _http_mcp_call(
            http_server.url,
            token,
            "tools/call",
            {
                "name": "relaypass_submit_decision",
                "arguments": {
                    "decision_id": dec["decision_id"],
                    "decision": "Use hmac.compare_digest on UTF-8 bytes.",
                    "decided_by": "remote-architect",
                    "must_preserve": ["constant-time auth comparison", "zero runtime deps"],
                    "next_state": "planning",
                },
            },
            session_id=sid,
            request_id=3,
        )
        assert _tool_payload(s_resp)["status"] == "resolved"

        # 4. Remote HTTP reviewer requests blocking-only revision (P1 blocking + P3 advisory).
        rev_resp, sid = _http_mcp_call(
            http_server.url,
            token,
            "tools/call",
            {
                "name": "relaypass_request_revision",
                "arguments": {
                    "job_id": job_id,
                    "thread_id": thread_id,
                    "reviewer": "remote-reviewer",
                    "summary": "Fix hardcoded token before merge",
                    "findings": [
                        "- P1: Remove hardcoded secret token in app.py:2",
                        "- P3: Optional style nit on spacing",
                    ],
                    "must_preserve": ["zero runtime deps"],
                },
            },
            session_id=sid,
            request_id=4,
        )
        rev_out = _tool_payload(rev_resp)
        assert rev_out["job_state"] == "changes_requested"
        assert rev_out["blocking_count"] == 1
        assert "P1: Remove hardcoded secret token" in rev_out["rework_prompt"]
        assert "P3: Optional style nit" not in rev_out["rework_prompt"]
        assert "zero runtime deps" in rev_out["rework_prompt"]

        # 5. Remote HTTP reviewer submits PASS after local fix.
        pass_resp, sid = _http_mcp_call(
            http_server.url,
            token,
            "tools/call",
            {
                "name": "relaypass_submit_review",
                "arguments": {
                    "job_id": job_id,
                    "thread_id": thread_id,
                    "verdict": "PASS",
                    "reviewer": "remote-reviewer",
                    "summary": "Blocking finding resolved cleanly.",
                },
            },
            session_id=sid,
            request_id=5,
        )
        assert _tool_payload(pass_resp)["job_state"] == "ready_for_final_review"

        # 6. Remote HTTP client calls relaypass_apply -> paused in WAITING_APPROVAL by --require-approval!
        apply_resp, sid = _http_mcp_call(
            http_server.url,
            token,
            "tools/call",
            {"name": "relaypass_apply", "arguments": {"job_id": job_id}},
            session_id=sid,
            request_id=6,
        )
        paused = _tool_payload(apply_resp)
        assert paused["status"] == "waiting_approval"
        approval_id = paused["approval"]["approval_id"]
        assert paused["approval"]["action"] == "relaypass_apply"
        assert f"relaypass approve {approval_id}" in paused["hint"]

        # 7. Local CLI `watch --once --format json` surfaces the pending approval count.
        rc_watch = cli.main(["watch", "--state-dir", str(state_dir), "--once", "--format", "json"])
        assert rc_watch == 0
        watch_data = json.loads(capsys.readouterr().out)
        assert watch_data["hub_pending_approvals"] == 1
        assert watch_data["hub_pending_decisions"] == 0

        # 8. Local CLI `hub snapshot --format html --output` builds offline read-only workbench HTML.
        out_html = tmp_path / "workbench.html"
        rc_snap = cli.main(
            ["hub", "snapshot", "--state-dir", str(state_dir), "--format", "html", "--output", str(out_html)]
        )
        assert rc_snap == 0
        snap_meta = json.loads(capsys.readouterr().out)
        assert snap_meta["ok"] is True
        html_text = out_html.read_text(encoding="utf-8")
        assert "<!DOCTYPE html>" in html_text
        assert approval_id in html_text
        assert "ready_for_final_review" in html_text
        assert "waiting_approval" in html_text

        # 9. Local CLI `relaypass approve <approval_id>` resolves approval & transitions thread cleanly.
        rc_approve = cli.main(["approve", approval_id, "--state-dir", str(state_dir), "--note", "Looks great"])
        assert rc_approve == 0
        approve_out = json.loads(capsys.readouterr().out)
        assert approve_out["ok"] is True
        assert approve_out["approval"]["status"] == "approved"

        # Verify remote HTTP client sees approved status via relaypass_approvals!
        chk_resp, sid = _http_mcp_call(
            http_server.url,
            token,
            "tools/call",
            {"name": "relaypass_approvals", "arguments": {"approval_id": approval_id}},
            session_id=sid,
            request_id=7,
        )
        assert _tool_payload(chk_resp)["approval"]["status"] == "approved"
    finally:
        http_server.stop()


def test_require_approval_pauses_high_risk_mutations_and_allows_readonly(tmp_path: Path, capsys: Any) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = JobStore(tmp_path / "state")
    policy = build_mcp_policy(allowed_roots=[repo], require_approval=True)
    server = RelaypassMcpServer(store, policy=policy)

    # Non-worktree start pauses in waiting_approval
    start_res = _tool_payload(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "relaypass_start",
                    "arguments": {"cwd": str(repo), "brief": "edit", "backend": "fake", "worktree": False},
                },
            }
        )
        or {}
    )
    assert start_res["status"] == "waiting_approval"
    assert start_res["approval"]["action"] == "non_worktree_write"

    # Unapproved verify_cmds pauses even when worktree=True
    verify_res = _tool_payload(
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "relaypass_start",
                    "arguments": {
                        "cwd": str(repo),
                        "brief": "edit",
                        "backend": "fake",
                        "worktree": True,
                        "verify_cmds": ["pytest -q"],
                    },
                },
            }
        )
        or {}
    )
    assert verify_res["status"] == "waiting_approval"
    assert verify_res["approval"]["action"] == "unapproved_verify_cmds"

    # Reject via CLI updates ticket cleanly
    aid = start_res["approval"]["approval_id"]
    assert cli.main(["reject", aid, "--state-dir", str(store.root), "--reason", "Use worktree"]) == 0
    rej_out = json.loads(capsys.readouterr().out)
    assert rej_out["approval"]["status"] == "rejected"
    assert HubStore(store.root).get_approval(aid)["decision_note"] == "Use worktree"

    # Hub status CLI works cleanly
    assert cli.main(["hub", "status", "--state-dir", str(store.root)]) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["ok"] is True
    assert status_out["pending_approvals"] == 1
