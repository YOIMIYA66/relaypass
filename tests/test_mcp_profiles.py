"""Tests for MCP --tool-profile filtering, fail-closed enforcement, and catalog snapshots."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path
from unittest.mock import Mock

import pytest

from relaypass import __version__, mcp_profiles
from relaypass.cli_parsers import build_parser
from relaypass.core import RelayError
from relaypass.mcp_http import McpHttpConfig, create_mcp_http_server, run_mcp_command
from relaypass.mcp_policy import _READ_ONLY_TOOLS, build_mcp_policy, check_tool_policy
from relaypass.mcp_profiles import (
    DEFAULT_TOOL_PROFILE,
    HUB_REVIEW_TOOLS,
    TOOL_PROFILE_NAMES,
    allowed_tools_for_profile,
    filter_tool_definitions,
    normalize_tool_profile,
    tool_annotations_for,
    tool_catalog_snapshot,
)
from relaypass.mcp_server import RelaypassMcpServer
from relaypass.mcp_tools import list_tool_definitions
from relaypass.store import JobStore


def test_hub_review_profile_tools_all_exist_in_registry() -> None:
    all_names = {tool["name"] for tool in list_tool_definitions()}
    assert HUB_REVIEW_TOOLS.issubset(all_names)
    assert len(HUB_REVIEW_TOOLS) == 16
    assert len(all_names) == 40
    for forbidden in (
        "relaypass_start",
        "relaypass_cycle",
        "relaypass_dispatch",
        "relaypass_apply",
        "relaypass_revert",
        "relaypass_prune",
        "relaypass_flow_run",
        "relaypass_approve",
    ):
        assert forbidden not in HUB_REVIEW_TOOLS


def test_normalize_and_filter_tool_profiles() -> None:
    assert normalize_tool_profile(None) == DEFAULT_TOOL_PROFILE
    assert normalize_tool_profile(" FULL ") == "full"
    assert normalize_tool_profile("Hub-Review") == "hub-review"
    assert allowed_tools_for_profile("full") is None
    assert allowed_tools_for_profile("hub-review") == HUB_REVIEW_TOOLS
    assert set(TOOL_PROFILE_NAMES) == {"full", "hub-review"}

    with pytest.raises(RelayError) as exc_info:
        normalize_tool_profile("unknown-profile")
    assert exc_info.value.code == "invalid_args"

    all_tools = list_tool_definitions()
    assert len(filter_tool_definitions(all_tools, "full")) == len(all_tools)
    filtered = filter_tool_definitions(all_tools, "hub-review")
    assert {tool["name"] for tool in filtered} == HUB_REVIEW_TOOLS


def test_mcp_server_filters_tools_list_and_blocks_disallowed_tools_fail_closed(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    policy = build_mcp_policy(tool_profile="hub-review")
    assert policy.to_summary()["tool_profile"] == "hub-review"
    server = RelaypassMcpServer(store, policy=policy)

    listed = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert listed is not None
    listed_names = {tool["name"] for tool in listed["result"]["tools"]}
    assert listed_names == HUB_REVIEW_TOOLS

    # Disallowed execution/mutation tools must fail closed on tools/call.
    for blocked_tool in ("relaypass_start", "relaypass_dispatch", "relaypass_apply", "relaypass_probe"):
        resp = server.handle_message({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": blocked_tool, "arguments": {}},
        })
        assert resp is not None
        assert resp["result"]["isError"] is True
        payload = json.loads(resp["result"]["content"][0]["text"])
        assert payload["error"]["code"] == "policy_denied"
        assert "hub-review" in payload["error"]["message"]

    # Allowed hub-review tools continue to work normally.
    allowed_resp = server.handle_message({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "relaypass_thread_list", "arguments": {}},
    })
    assert allowed_resp is not None
    assert allowed_resp["result"]["isError"] is False


def test_cli_mcp_tool_profile_wires_policy_even_without_other_flags(tmp_path: Path) -> None:
    parser = build_parser()
    args = parser.parse_args(["mcp", "--tool-profile", "hub-review"])
    serve = Mock(return_value=0)
    assert run_mcp_command(args, JobStore(tmp_path / "state"), stdio_fn=serve) == 0
    server = serve.call_args.args[0]
    assert server.policy is not None
    assert server.policy.tool_profile == "hub-review"

    default_args = parser.parse_args(["mcp"])
    serve_default = Mock(return_value=0)
    assert run_mcp_command(default_args, JobStore(tmp_path / "state"), stdio_fn=serve_default) == 0
    assert serve_default.call_args.args[0].policy is None


def test_http_mcp_enforces_tool_profile_on_list_and_call(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    policy = build_mcp_policy(tool_profile="hub-review")
    mcp_server = RelaypassMcpServer(store, policy=policy)
    http_server = create_mcp_http_server(
        mcp_server,
        McpHttpConfig(host="127.0.0.1", port=0, allow_no_auth=True),
    )
    thread = threading.Thread(target=http_server.serve_forever, daemon=True)
    thread.start()
    try:
        url = http_server.url

        def post(body: dict[str, object], session_id: str | None = None) -> tuple[dict[str, object], str | None]:
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if session_id:
                headers["Mcp-Session-Id"] = session_id
            req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8")), resp.headers.get("Mcp-Session-Id")

        _, sid = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        listed, _ = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sid)
        assert {t["name"] for t in listed["result"]["tools"]} == HUB_REVIEW_TOOLS  # type: ignore[index]

        denied, _ = post(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "relaypass_cycle", "arguments": {}},
            },
            sid,
        )
        assert denied["result"]["isError"] is True  # type: ignore[index]
        assert "policy_denied" in denied["result"]["content"][0]["text"]  # type: ignore[index]
    finally:
        http_server.stop()
        thread.join(timeout=5)


def test_tool_catalog_snapshot_is_deterministic_and_sensitive_to_changes() -> None:
    tools = list_tool_definitions()
    snap_full = tool_catalog_snapshot(tools, version=__version__, profile="full")
    snap_full_again = tool_catalog_snapshot(list(reversed(tools)), version=__version__, profile="full")
    snap_hub = tool_catalog_snapshot(tools, version=__version__, profile="hub-review")

    assert snap_full == snap_full_again
    assert snap_full["tool_count"] == 40
    assert snap_hub["tool_count"] == 16
    assert snap_full["tools_hash"] != snap_hub["tools_hash"]
    assert len(snap_full["tools_hash"]) == 16


def test_check_tool_policy_blocks_unknown_tool_under_profile(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    policy = build_mcp_policy(tool_profile="hub-review")
    with pytest.raises(RelayError) as exc_info:
        check_tool_policy(policy, store, "nonexistent_tool", {})
    assert exc_info.value.code == "policy_denied"


def test_all_tools_declare_valid_annotations_with_read_only_policy_parity() -> None:
    tools = list_tool_definitions()
    assert len(tools) == 40
    assert mcp_profiles._READ_ONLY_TOOLS == _READ_ONLY_TOOLS
    buckets = (
        mcp_profiles._READ_ONLY_TOOLS,
        mcp_profiles._IDEMPOTENT_WRITE_TOOLS,
        mcp_profiles._NON_IDEMPOTENT_WRITE_TOOLS,
        mcp_profiles._DESTRUCTIVE_LOCAL_TOOLS,
        mcp_profiles._OPEN_WORLD_REVIEW_TOOLS,
        mcp_profiles._OPEN_WORLD_EXECUTION_TOOLS,
    )
    assert sum(len(bucket) for bucket in buckets) == len(tools)
    assert set().union(*buckets) == {tool["name"] for tool in tools}
    expected_keys = {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}
    for tool in tools:
        annotations = tool["annotations"]
        assert set(annotations) == expected_keys
        assert all(isinstance(value, bool) for value in annotations.values())
        if tool["name"] in _READ_ONLY_TOOLS:
            assert annotations["readOnlyHint"] is True
            assert annotations["destructiveHint"] is False
            assert annotations["openWorldHint"] is False
        else:
            assert annotations["readOnlyHint"] is False


def test_annotations_classify_hub_write_destructive_and_backend_tools() -> None:
    by_name = {tool["name"]: tool["annotations"] for tool in list_tool_definitions()}
    for name in (
        "relaypass_submit_decision",
        "relaypass_post_message",
        "relaypass_thread_update",
        "relaypass_submit_review",
        "relaypass_request_revision",
        "relaypass_artifact_put",
    ):
        assert by_name[name]["destructiveHint"] is False
        assert by_name[name]["openWorldHint"] is False
    assert by_name["relaypass_submit_decision"]["idempotentHint"] is True
    assert by_name["relaypass_post_message"]["idempotentHint"] is False
    assert by_name["relaypass_artifact_put"]["idempotentHint"] is False

    for name in (
        "relaypass_apply",
        "relaypass_revert",
        "relaypass_prune",
        "relaypass_start",
        "relaypass_cycle",
        "relaypass_dispatch",
    ):
        assert by_name[name]["destructiveHint"] is True
    for name in ("relaypass_start", "relaypass_review", "relaypass_dispatch"):
        assert by_name[name]["openWorldHint"] is True


def test_annotations_fail_closed_for_unknown_tool_and_return_fresh_dicts() -> None:
    assert tool_annotations_for("unknown_future_tool") == {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    }
    first = tool_annotations_for("relaypass_probe")
    first["readOnlyHint"] = False
    assert tool_annotations_for("relaypass_probe")["readOnlyHint"] is True


def test_tool_catalog_snapshot_changes_when_description_or_annotations_change() -> None:
    baseline = tool_catalog_snapshot(list_tool_definitions(), version=__version__, profile="full")

    desc_tools = list_tool_definitions()
    desc_tools[0]["description"] = desc_tools[0]["description"] + " (edited)"
    assert tool_catalog_snapshot(desc_tools, version=__version__, profile="full")["tools_hash"] != baseline["tools_hash"]

    ann_tools = list_tool_definitions()
    ann_tools[0]["annotations"]["readOnlyHint"] = not ann_tools[0]["annotations"]["readOnlyHint"]
    assert tool_catalog_snapshot(ann_tools, version=__version__, profile="full")["tools_hash"] != baseline["tools_hash"]
