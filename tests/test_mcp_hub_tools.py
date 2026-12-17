"""Tests for Collaboration Hub & External Reviewer MCP tools."""

from __future__ import annotations

from pathlib import Path

import pytest

from relaypass.core import RelayError
from relaypass.hub_store import (
    APPROVAL_STATES,
    COLLAB_STATES,
    MESSAGE_KINDS,
    MESSAGE_ROLES,
)
from relaypass.mcp_hub_tools import (
    HUB_READ_ONLY_TOOLS,
    HUB_TOOL_NAMES,
    build_hub_tool_specs,
)
from relaypass.mcp_policy import McpPolicy, check_tool_policy
from hub_mcp_helpers import _call, _create_job, _hub, _job_store, _patch_path

# Synthetic key assembled at runtime so static secret scanners never flag this file.
_AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"


# ---------------------------------------------------------------------------
# Specs & exports
# ---------------------------------------------------------------------------


def test_build_hub_tool_specs_structure_and_exports() -> None:
    specs = build_hub_tool_specs()
    assert len(specs) == 17
    names = [spec[0] for spec in specs]
    assert len(set(names)) == 17
    assert set(names) == HUB_TOOL_NAMES
    assert len(HUB_TOOL_NAMES) == 17
    assert HUB_READ_ONLY_TOOLS == frozenset({
        "relaypass_artifact_get",
        "relaypass_artifact_list",
        "relaypass_thread_list",
        "relaypass_thread_get",
        "relaypass_inbox",
        "relaypass_approvals",
        "relaypass_decisions",
    })
    assert HUB_READ_ONLY_TOOLS <= HUB_TOOL_NAMES

    kinds = {"string", "boolean", "integer", "number", "array", "object"}
    for name, description, properties, required, handler in specs:
        assert isinstance(name, str) and name
        assert isinstance(description, str) and description
        assert isinstance(properties, dict) and properties
        assert isinstance(required, tuple)
        assert set(required) <= set(properties)
        assert callable(handler)
        for prop_name, prop in properties.items():
            assert isinstance(prop_name, str) and prop_name
            assert isinstance(prop, tuple) and len(prop) in (2, 3)
            assert prop[0] in kinds
            assert isinstance(prop[1], str) and prop[1]
            if len(prop) == 3:
                assert isinstance(prop[2], dict)

    spec_map = {spec[0]: spec for spec in specs}
    create_props = spec_map["relaypass_thread_create"][2]
    assert create_props["state"][2]["enum"] == sorted(COLLAB_STATES)
    assert create_props["state"][2]["default"] == "open"
    list_props = spec_map["relaypass_thread_list"][2]
    assert list_props["limit"][2] == {"default": 50, "minimum": 1, "maximum": 200}
    post_props = spec_map["relaypass_post_message"][2]
    assert post_props["role"][2]["enum"] == sorted(MESSAGE_ROLES)
    assert post_props["kind"][2]["enum"] == sorted(MESSAGE_KINDS)
    review_props = spec_map["relaypass_submit_review"][2]
    assert review_props["verdict"][2]["enum"] == ["PASS", "CHANGES_REQUESTED"]
    approvals_props = spec_map["relaypass_approvals"][2]
    assert approvals_props["status"][2]["enum"] == sorted(APPROVAL_STATES)
    decisions_props = spec_map["relaypass_decisions"][2]
    assert decisions_props["status"][2]["enum"] == ["cancelled", "pending", "resolved"]
    assert decisions_props["limit"][2] == {"default": 50, "minimum": 1, "maximum": 200}
    reserve_props = spec_map["relaypass_reserve_files"][2]
    assert reserve_props["ttl_seconds"][2] == {"default": 1800, "minimum": 1, "maximum": 86400}


# ---------------------------------------------------------------------------
# Threads & mailbox
# ---------------------------------------------------------------------------


def test_thread_create_list_get_preserves_collab_and_exec_state(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    job_id = _create_job(store, job_id="job-linked-1", state="changes_requested")

    created = _call(store, "relaypass_thread_create", {
        "title": "Refactor auth",
        "goal": "Harden auth",
        "cwd": str(tmp_path),
        "job_id": job_id,
        "must_preserve": ["Keep public API stable", "Keep public API stable"],
        "thread_id": "thr-main",
        "state": "planning",
    })
    assert created["thread_id"] == "thr-main"
    assert created["state"] == "planning"
    assert created["created_by"] == "coordinator"
    assert created["must_preserve"] == ["Keep public API stable"]

    listed = _call(store, "relaypass_thread_list", {"state": "planning", "job_id": job_id})
    assert listed["count"] == 1
    assert listed["threads"][0]["thread_id"] == "thr-main"
    assert _call(store, "relaypass_thread_list", {"state": "open"}) == {"threads": [], "count": 0}

    detail = _call(store, "relaypass_thread_get", {"thread_id": "thr-main"})
    assert detail["state"] == "planning"
    assert detail["exec_state"] == "changes_requested"
    assert detail["messages_count"] == 0
    assert detail["pending_decisions"] == 0
    assert detail["pending_approvals"] == 0
    assert detail["external_reviews"] == 0
    assert detail["active_reservations"] == 0

    minimal = _call(store, "relaypass_thread_get", {"thread_id": "thr-main", "include_details": False})
    assert "messages_count" not in minimal
    assert minimal["exec_state"] == "changes_requested"

    orphan = _call(store, "relaypass_thread_create", {"title": "No job", "job_id": "job-missing"})
    orphan_detail = _call(store, "relaypass_thread_get", {"thread_id": orphan["thread_id"]})
    assert orphan_detail["exec_state"] is None

    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_thread_create", {"title": "Bad state", "state": "bogus"})
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_thread_get", {"thread_id": "thr-missing"})
    assert exc.value.code == "thread_not_found"
    assert hub.get_thread("thr-main")["state"] == "planning"


def test_post_message_idempotency_and_inbox_cursor_pagination(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    thread_id = _call(store, "relaypass_thread_create", {"title": "Mailbox"})["thread_id"]

    first = _call(store, "relaypass_post_message", {
        "thread_id": thread_id,
        "sender": "implementer",
        "body": "implementation ready",
        "idempotency_key": "msg-1",
    })
    assert first["seq"] == 1
    assert first["deduplicated"] is False

    duplicate = _call(store, "relaypass_post_message", {
        "thread_id": thread_id,
        "sender": "implementer",
        "body": "implementation ready",
        "idempotency_key": "msg-1",
    })
    assert duplicate["deduplicated"] is True
    assert duplicate["message_id"] == first["message_id"]

    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_post_message", {
            "thread_id": thread_id,
            "sender": "implementer",
            "body": "changed payload",
            "idempotency_key": "msg-1",
        })
    assert exc.value.code == "idempotency_conflict"

    _call(store, "relaypass_post_message", {
        "thread_id": thread_id,
        "sender": "architect",
        "role": "architect",
        "body": "acknowledged",
        "recipient": "implementer",
    })
    _call(store, "relaypass_post_message", {
        "thread_id": thread_id,
        "sender": "reviewer",
        "role": "reviewer",
        "body": "reviewing",
        "kind": "review",
    })

    page1 = _call(store, "relaypass_inbox", {"thread_id": thread_id, "limit": 2})
    assert len(page1["messages"]) == 2
    assert page1["has_more"] is True
    assert page1["next_cursor"] == 2

    page2 = _call(store, "relaypass_inbox", {
        "thread_id": thread_id,
        "cursor": page1["next_cursor"],
        "limit": 2,
    })
    assert [message["seq"] for message in page2["messages"]] == [3]
    assert page2["has_more"] is False

    architect_only = _call(store, "relaypass_inbox", {"thread_id": thread_id, "role": "architect"})
    assert [message["kind"] for message in architect_only["messages"]] == ["message"]
    assert architect_only["messages"][0]["recipient"] == "implementer"

    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_inbox", {"thread_id": "bad id"})
    assert exc.value.code == "invalid_args"


# ---------------------------------------------------------------------------
# Structured decisions
# ---------------------------------------------------------------------------


def test_request_decision_auto_context_and_submit_decision_invariants(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    job_id = _create_job(
        store,
        job_id="job-decision-1",
        state="awaiting_review",
        rounds=[{"round_index": 1}],
        last_verify={"passed": True},
        last_review={"verdict": "CHANGES_REQUESTED", "summary": "Fix timeout path"},
        gate_details={"in_scope_files": ["relaypass/app.py"]},
    )
    _patch_path(store, job_id).write_text(
        "diff --git a/app.py b/app.py\n+token=" + _AWS_KEY + "\n",
        encoding="utf-8",
        newline="\n",
    )
    thread_id = _call(store, "relaypass_thread_create", {
        "title": "Decision thread",
        "job_id": job_id,
        "cwd": str(tmp_path),
    })["thread_id"]

    requested = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Should we keep backward compatibility?",
        "options": ["Keep compat", "Break compat"],
        "requested_by": "implementer",
    })
    assert requested["status"] == "pending"
    assert requested["job_id"] == job_id
    assert job_id in requested["context_packet"]
    assert "awaiting_review" in requested["context_packet"]
    assert "Fix timeout path" in requested["context_packet"]
    assert "diff --git a/app.py b/app.py" in requested["diff_excerpt"]
    assert "[REDACTED:aws_access_key]" in requested["diff_excerpt"]
    assert _AWS_KEY not in requested["diff_excerpt"]
    assert requested["handoff_prompt"] == (
        f"Process pending relaypass decision {requested['decision_id']} (thread {thread_id}) via MCP."
    )
    assert hub.get_thread(thread_id, include_details=False)["state"] == "waiting_decision"

    explicit_diff = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Second question with explicit diff",
        "diff_excerpt": "custom diff",
        "requested_by": "implementer",
    })
    assert explicit_diff["diff_excerpt"] == "custom diff"
    assert job_id in explicit_diff["context_packet"]

    no_auto = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Manual context only",
        "context_packet": "caller context",
        "auto_context": False,
        "requested_by": "implementer",
    })
    assert no_auto["context_packet"] == "caller context"
    assert no_auto["diff_excerpt"] == ""

    resolved = _call(store, "relaypass_submit_decision", {
        "decision_id": requested["decision_id"],
        "decision": "Keep compat",
        "rationale": "Public API stability matters",
        "must_preserve": ["Keep public API stable", "Keep CLI flags stable"],
    })
    assert resolved["status"] == "resolved"
    assert resolved["decision"] == "Keep compat"
    assert resolved["decided_by"] == "architect"
    assert resolved["rationale"] == "Public API stability matters"
    assert resolved["must_preserve"] == ["Keep public API stable", "Keep CLI flags stable"]
    thread = hub.get_thread(thread_id, include_details=False)
    assert thread["state"] == "waiting_decision"
    assert thread["must_preserve"] == ["Keep public API stable", "Keep CLI flags stable"]

    _call(store, "relaypass_submit_decision", {
        "decision_id": explicit_diff["decision_id"],
        "decision": "Option A",
    })
    _call(store, "relaypass_submit_decision", {
        "decision_id": no_auto["decision_id"],
        "decision": "Option B",
    })
    assert hub.get_thread(thread_id, include_details=False)["state"] == "planning"

    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_submit_decision", {
            "decision_id": requested["decision_id"],
            "decision": "Again",
        })
    assert exc.value.code == "decision_not_pending"


def test_decisions_fetch_list_filter_fail_closed_and_read_only_policy(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    thread_a = _call(store, "relaypass_thread_create", {"title": "Decision A"})["thread_id"]
    thread_b = _call(store, "relaypass_thread_create", {"title": "Decision B"})["thread_id"]

    pending = _call(store, "relaypass_request_decision", {
        "thread_id": thread_a,
        "question": "Keep legacy flag?",
        "options": ["Keep", "Remove"],
        "context_packet": "legacy flag controls API",
        "diff_excerpt": "diff --git a/x.py b/x.py",
        "auto_context": False,
    })
    resolved = _call(store, "relaypass_request_decision", {
        "thread_id": thread_a,
        "question": "Rename helper?",
        "auto_context": False,
    })
    _call(store, "relaypass_submit_decision", {
        "decision_id": resolved["decision_id"],
        "decision": "Rename",
    })
    _call(store, "relaypass_request_decision", {
        "thread_id": thread_b,
        "question": "Other thread?",
        "auto_context": False,
    })

    fetched = _call(store, "relaypass_decisions", {"decision_id": pending["decision_id"]})
    assert fetched == {"decision": _hub(store).get_decision(pending["decision_id"])}
    assert fetched["decision"]["question"] == "Keep legacy flag?"
    assert fetched["decision"]["options"] == ["Keep", "Remove"]
    assert fetched["decision"]["context_packet"] == "legacy flag controls API"
    assert fetched["decision"]["diff_excerpt"] == "diff --git a/x.py b/x.py"
    assert fetched["decision"]["status"] == "pending"

    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_decisions", {"decision_id": "dec-missing"})
    assert exc.value.code == "decision_not_found"

    thread_items = _call(store, "relaypass_decisions", {"thread_id": thread_a})
    assert thread_items["count"] == 2
    assert {item["decision_id"] for item in thread_items["decisions"]} == {
        pending["decision_id"],
        resolved["decision_id"],
    }
    pending_only = _call(store, "relaypass_decisions", {"thread_id": thread_a, "status": "pending"})
    assert [item["decision_id"] for item in pending_only["decisions"]] == [pending["decision_id"]]
    limited = _call(store, "relaypass_decisions", {"limit": 1})
    assert limited["count"] == 1
    assert _call(store, "relaypass_decisions", {"status": "cancelled"}) == {"decisions": [], "count": 0}

    check_tool_policy(
        McpPolicy(read_only=True),
        store,
        "relaypass_decisions",
        {"thread_id": thread_a, "status": "pending"},
    )


def test_thread_get_include_details_attaches_decisions_and_reviews(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    job_id = _create_job(store, job_id="job-thread-details", state="awaiting_review")
    thread_id = _call(store, "relaypass_thread_create", {
        "title": "Details",
        "job_id": job_id,
    })["thread_id"]

    decision = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Ship this change?",
        "options": ["Ship", "Hold"],
        "context_packet": "context for reviewer",
        "auto_context": False,
    })
    _call(store, "relaypass_request_revision", {
        "job_id": job_id,
        "thread_id": thread_id,
        "reviewer": "ext",
        "summary": "Fix bug",
        "findings": ["P1: null deref"],
    })

    detail = _call(store, "relaypass_thread_get", {"thread_id": thread_id})
    assert detail["pending_decisions"] == 1
    assert detail["external_reviews"] == 1
    assert len(detail["decisions"]) == 1
    assert detail["decisions"][0]["decision_id"] == decision["decision_id"]
    assert detail["decisions"][0]["question"] == "Ship this change?"
    assert detail["decisions"][0]["options"] == ["Ship", "Hold"]
    assert detail["decisions"][0]["context_packet"] == "context for reviewer"
    assert len(detail["reviews"]) == 1
    assert detail["reviews"][0]["summary"] == "Fix bug"

    compact = _call(store, "relaypass_thread_get", {"thread_id": thread_id, "include_details": False})
    assert "decisions" not in compact
    assert "reviews" not in compact
    assert "messages_count" not in compact
    assert "pending_decisions" not in compact
    assert compact["exec_state"] == "changes_requested"
