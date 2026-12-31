"""Tests for Collaboration Hub & External Reviewer MCP tools."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

import relaypass.hub_review as hub_review
import relaypass.mcp_hub_decisions as mcp_hub_decisions
from relaypass.core import RelayError
from relaypass.hub_store import (
    APPROVAL_STATES,
    COLLAB_STATES,
    MESSAGE_KINDS,
    MESSAGE_ROLES,
    HubStore,
)
from relaypass.mcp_hub_tools import (
    HUB_READ_ONLY_TOOLS,
    HUB_TOOL_NAMES,
    build_hub_tool_specs,
)
from relaypass.mcp_policy import McpPolicy, build_mcp_policy, check_tool_policy
from relaypass.mcp_server import RelaypassMcpServer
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
    request_props = spec_map["relaypass_request_decision"][2]
    assert request_props["supersede_decision_ids"][0] == "array"
    assert request_props["review_target"][0] == "string"
    assert request_props["scope_paths"][0] == "array"
    assert request_props["scope_paths"][2] == {"items": {"type": "string"}}
    submit_props = spec_map["relaypass_submit_decision"][2]
    assert submit_props["message_role"][2] == {"enum": sorted(MESSAGE_ROLES), "default": "reviewer"}
    assert submit_props["message_kind"][2] == {"enum": sorted(MESSAGE_KINDS), "default": "review"}
    for prop_name in (
        "message_body", "message_sender", "artifact_refs", "idempotency_key",
        "cancel_decision_ids", "expected_head", "review_target", "scope_paths", "cwd",
    ):
        assert prop_name in submit_props
    assert submit_props["review_target"][0] == "string"
    assert submit_props["scope_paths"][0] == "array"
    assert submit_props["scope_paths"][2] == {"items": {"type": "string"}}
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
    assert "decision_summary" not in compact
    assert compact["exec_state"] == "changes_requested"


# ---------------------------------------------------------------------------
# Atomic decision writeback, expected_head, supersede & decision summary
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, encoding="utf-8"
    )


def _init_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.autocrlf", "false")
    return repo


def _commit_file(repo: Path, name: str, text: str, message: str = "commit") -> str:
    (repo / name).write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def test_submit_decision_atomic_writeback_and_idempotent_retry(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    thread_id = _call(store, "relaypass_thread_create", {"title": "Writeback"})["thread_id"]
    current = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Ship the change?",
        "auto_context": False,
        "decision_id": "dec-current",
    })
    obsolete = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Old ticket?",
        "auto_context": False,
        "decision_id": "dec-obsolete",
    })
    submit_args: dict[str, Any] = {
        "decision_id": current["decision_id"],
        "decision": "ship",
        "decided_by": "human",
        "rationale": "ready",
        "must_preserve": ["compat"],
        "next_state": "planning",
        "message_body": "Approved with evidence",
        "message_role": "reviewer",
        "message_kind": "review",
        "artifact_refs": ["reports/verify.txt"],
        "idempotency_key": "submit-1",
        "cancel_decision_ids": [obsolete["decision_id"]],
    }
    result = _call(store, "relaypass_submit_decision", submit_args)
    assert result["status"] == "resolved"
    assert result["decision"] == "ship"
    assert result["must_preserve"] == ["compat"]
    assert result["thread_state"] == "planning"
    assert result["remaining_pending_decisions"] == 0
    assert result["cancelled_decision_ids"] == [obsolete["decision_id"]]
    assert result["writeback_verified"] is True
    assert result["deduplicated"] is False
    assert result["verified_head"] is None
    message = result["message"]
    assert message["message_id"] == result["message_id"]
    assert message["thread_id"] == thread_id
    assert message["sender"] == "human"
    assert message["role"] == "reviewer"
    assert message["kind"] == "review"
    assert message["body"] == "Approved with evidence"
    assert message["artifact_refs"] == ["reports/verify.txt"]
    assert hub.get_decision(obsolete["decision_id"])["status"] == "cancelled"
    inbox = _call(store, "relaypass_inbox", {"thread_id": thread_id})
    assert [item["message_id"] for item in inbox["messages"]] == [result["message_id"]]
    thread = _call(store, "relaypass_thread_get", {"thread_id": thread_id})
    assert thread["state"] == "planning"
    assert thread["must_preserve"] == ["compat"]
    assert thread["messages_count"] == 1

    retried = _call(store, "relaypass_submit_decision", submit_args)
    assert retried["deduplicated"] is True
    assert retried["message_id"] == result["message_id"]
    assert retried["writeback_verified"] is True
    assert len(_call(store, "relaypass_inbox", {"thread_id": thread_id})["messages"]) == 1

    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_submit_decision", {**submit_args, "decision": "different"})
    assert exc.value.code == "idempotency_conflict"


def test_request_decision_supersede_decision_ids_via_mcp(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    thread_id = _call(store, "relaypass_thread_create", {"title": "Supersede"})["thread_id"]
    old = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Old question?",
        "auto_context": False,
        "decision_id": "dec-old",
    })
    replacement = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "New question?",
        "auto_context": False,
        "decision_id": "dec-new",
        "supersede_decision_ids": [old["decision_id"]],
    })
    assert replacement["status"] == "pending"
    assert replacement["superseded_decision_ids"] == [old["decision_id"]]
    cancelled = _hub(store).get_decision(old["decision_id"])
    assert cancelled["status"] == "cancelled"
    assert cancelled["rationale"] == "Superseded by dec-new"
    assert _call(store, "relaypass_thread_get", {"thread_id": thread_id})["state"] == "waiting_decision"


def test_submit_decision_expected_head_matches_full_and_prefix(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "repo")
    head = _commit_file(repo, "f.txt", "one\n")

    thread_with_cwd = _call(store, "relaypass_thread_create", {
        "title": "Head full",
        "cwd": str(repo),
    })["thread_id"]
    first = _call(store, "relaypass_request_decision", {
        "thread_id": thread_with_cwd,
        "question": "Full head?",
        "auto_context": False,
        "decision_id": "dec-full",
    })
    resolved = _call(store, "relaypass_submit_decision", {
        "decision_id": first["decision_id"],
        "decision": "go",
        "expected_head": head,
    })
    assert resolved["status"] == "resolved"
    assert resolved["verified_head"] == head

    thread_no_cwd = _call(store, "relaypass_thread_create", {"title": "Head prefix"})["thread_id"]
    second = _call(store, "relaypass_request_decision", {
        "thread_id": thread_no_cwd,
        "question": "Prefix head?",
        "auto_context": False,
        "decision_id": "dec-prefix",
    })
    prefix_resolved = _call(store, "relaypass_submit_decision", {
        "decision_id": second["decision_id"],
        "decision": "go",
        "expected_head": head[:7].upper(),
        "cwd": str(repo),
    })
    assert prefix_resolved["status"] == "resolved"
    assert prefix_resolved["verified_head"] == head

    no_cwd_decision = _call(store, "relaypass_request_decision", {
        "thread_id": thread_no_cwd,
        "question": "Missing cwd?",
        "auto_context": False,
        "decision_id": "dec-nocwd",
    })
    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_submit_decision", {
            "decision_id": no_cwd_decision["decision_id"],
            "decision": "go",
            "expected_head": head,
        })
    assert exc.value.code == "invalid_args"
    assert hub.get_decision(no_cwd_decision["decision_id"])["status"] == "pending"


@pytest.mark.parametrize("bad_head", ["zzzzzzz", "abc123", "a" * 41, "deadbee!"])
def test_submit_decision_expected_head_rejects_invalid_format(tmp_path: Path, bad_head: str) -> None:
    store = _job_store(tmp_path)
    repo = _init_repo(tmp_path / "repo")
    _commit_file(repo, "f.txt", "one\n")
    thread_id = _call(store, "relaypass_thread_create", {"title": "Bad head", "cwd": str(repo)})["thread_id"]
    decision = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Bad head?",
        "auto_context": False,
        "decision_id": "dec-bad-head",
    })
    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_submit_decision", {
            "decision_id": decision["decision_id"],
            "decision": "go",
            "expected_head": bad_head,
        })
    assert exc.value.code == "invalid_args"
    assert exc.value.message == "expected_head must be a 7-40 character hex git commit SHA"
    assert _hub(store).get_decision(decision["decision_id"])["status"] == "pending"


def test_submit_decision_expected_head_mismatch_fails_closed_without_writes(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "repo")
    stale_head = _commit_file(repo, "f.txt", "one\n")
    thread_id = _call(store, "relaypass_thread_create", {"title": "Drift", "cwd": str(repo)})["thread_id"]
    current = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Ship?",
        "auto_context": False,
        "decision_id": "dec-drift",
    })
    obsolete = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Obsolete?",
        "auto_context": False,
        "decision_id": "dec-drift-old",
    })
    new_head = _commit_file(repo, "f.txt", "two\n", "advance")
    assert new_head != stale_head

    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_submit_decision", {
            "decision_id": current["decision_id"],
            "decision": "ship",
            "expected_head": stale_head,
            "message_body": "must not persist",
            "idempotency_key": "drift-key",
            "cancel_decision_ids": [obsolete["decision_id"]],
        })
    assert exc.value.code == "head_mismatch"
    assert exc.value.message == f"HEAD mismatch: expected {stale_head}, actual {new_head}"
    assert hub.get_decision(current["decision_id"])["status"] == "pending"
    assert hub.get_decision(obsolete["decision_id"])["status"] == "pending"
    assert _call(store, "relaypass_inbox", {"thread_id": thread_id})["messages"] == []
    thread = _call(store, "relaypass_thread_get", {"thread_id": thread_id})
    assert thread["state"] == "waiting_decision"
    assert thread["messages_count"] == 0


def test_submit_decision_expected_head_idempotent_retry_after_head_advances(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    repo = _init_repo(tmp_path / "repo")
    head = _commit_file(repo, "f.txt", "one\n")
    thread_id = _call(store, "relaypass_thread_create", {"title": "Retry", "cwd": str(repo)})["thread_id"]
    decision = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Ship?",
        "auto_context": False,
        "decision_id": "dec-retry",
    })
    submit_args: dict[str, Any] = {
        "decision_id": decision["decision_id"],
        "decision": "ship",
        "expected_head": head,
        "message_body": "approved",
        "idempotency_key": "retry-key",
    }
    first = _call(store, "relaypass_submit_decision", submit_args)
    assert first["status"] == "resolved"
    assert first["deduplicated"] is False
    assert first["verified_head"] == head
    assert _commit_file(repo, "f.txt", "two\n", "advance") != head

    retried = _call(store, "relaypass_submit_decision", submit_args)
    assert retried["deduplicated"] is True
    assert retried["verified_head"] is None
    assert retried["message_id"] == first["message_id"]
    assert len(_call(store, "relaypass_inbox", {"thread_id": thread_id})["messages"]) == 1

    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_submit_decision", {**submit_args, "decision": "other"})
    assert exc.value.code == "idempotency_conflict"


def test_thread_get_decision_summary_distinguishes_resolved_from_pending(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    thread_id = _call(store, "relaypass_thread_create", {"title": "Summary"})["thread_id"]
    older_pending = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Still open?",
        "auto_context": False,
        "decision_id": "dec-a-pending",
    })
    resolved = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Ship?",
        "auto_context": False,
        "decision_id": "dec-b-resolved",
    })
    submitted = _call(store, "relaypass_submit_decision", {
        "decision_id": resolved["decision_id"],
        "decision": "ship",
        "decided_by": "human",
        "rationale": "verified",
        "message_body": "Verdict: ship",
        "idempotency_key": "summary-key",
    })
    detail = _call(store, "relaypass_thread_get", {"thread_id": thread_id})
    assert detail["state"] == "waiting_decision"
    assert detail["pending_decisions"] == 1
    summary = detail["decision_summary"]
    assert summary["thread_state"] == "waiting_decision"
    assert summary["pending_count"] == 1
    assert summary["pending_decision_ids"] == [older_pending["decision_id"]]
    assert summary["latest_decision"]["decision_id"] == resolved["decision_id"]
    assert summary["latest_decision"]["message_id"] == submitted["message_id"]
    assert summary["latest_resolved_decision"] == {
        "decision_id": resolved["decision_id"],
        "status": "resolved",
        "decision": "ship",
        "decided_by": "human",
        "resolved_at": submitted["resolved_at"],
        "message_id": submitted["message_id"],
    }

    compact = _call(store, "relaypass_thread_get", {"thread_id": thread_id, "include_details": False})
    assert "decision_summary" not in compact


def _mcp_call(server: RelaypassMcpServer, name: str, arguments: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    response = server.handle_message({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })
    assert response is not None
    result = response["result"]
    if result["isError"]:
        return True, json.loads(result["content"][0]["text"])["error"]
    return False, result["structuredContent"]


def test_mcp_server_submit_decision_rejects_explicit_cwd_outside_allowed_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    allowed = _init_repo(tmp_path / "allowed" / "repo")
    outside = _init_repo(tmp_path / "outside" / "repo")
    outside_head = _commit_file(outside, "b.txt", "no\n")
    thread_id = hub.create_thread(title="Outside explicit", cwd=str(allowed))["thread_id"]
    hub.request_decision(thread_id, question="Q?", requested_by="impl", decision_id="dec-outside-explicit")
    calls: list[str] = []

    def spy(path: Path) -> str | None:
        calls.append(str(path))
        return outside_head

    monkeypatch.setattr(mcp_hub_decisions, "resolve_head", spy)
    server = RelaypassMcpServer(store, policy=build_mcp_policy(allowed_roots=[allowed]))
    is_error, payload = _mcp_call(server, "relaypass_submit_decision", {
        "decision_id": "dec-outside-explicit",
        "decision": "go",
        "expected_head": outside_head,
        "cwd": str(outside),
    })
    assert is_error is True
    assert payload["code"] == "policy_denied"
    assert calls == []
    assert hub.get_decision("dec-outside-explicit")["status"] == "pending"
    assert _call(store, "relaypass_inbox", {"thread_id": thread_id})["messages"] == []


def test_mcp_server_submit_decision_rejects_inherited_thread_cwd_outside_allowed_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    allowed = _init_repo(tmp_path / "allowed" / "repo")
    outside = _init_repo(tmp_path / "outside" / "repo")
    outside_head = _commit_file(outside, "b.txt", "no\n")
    thread_id = hub.create_thread(title="Outside inherited", cwd=str(outside))["thread_id"]
    hub.request_decision(thread_id, question="Q?", requested_by="impl", decision_id="dec-outside-inherited")
    calls: list[str] = []

    def spy(path: Path) -> str | None:
        calls.append(str(path))
        return outside_head

    monkeypatch.setattr(mcp_hub_decisions, "resolve_head", spy)
    server = RelaypassMcpServer(store, policy=build_mcp_policy(allowed_roots=[allowed]))
    is_error, payload = _mcp_call(server, "relaypass_submit_decision", {
        "decision_id": "dec-outside-inherited",
        "decision": "go",
        "expected_head": outside_head,
        "message_body": "must not persist",
    })
    assert is_error is True
    assert payload["code"] == "policy_denied"
    assert calls == []
    assert hub.get_decision("dec-outside-inherited")["status"] == "pending"
    assert _call(store, "relaypass_inbox", {"thread_id": thread_id})["messages"] == []


def test_mcp_server_submit_decision_verifies_expected_head_on_inherited_thread_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "allowed" / "repo")
    head = _commit_file(repo, "a.txt", "one\n")
    thread_id = hub.create_thread(title="Inside inherited", cwd=str(repo))["thread_id"]
    hub.request_decision(thread_id, question="Q1?", requested_by="impl", decision_id="dec-head-ok")
    hub.request_decision(thread_id, question="Q2?", requested_by="impl", decision_id="dec-head-bad")
    calls: list[str] = []
    real_resolve = mcp_hub_decisions.resolve_head

    def spy(path: Path) -> str | None:
        calls.append(str(path))
        return real_resolve(path)

    monkeypatch.setattr(mcp_hub_decisions, "resolve_head", spy)
    server = RelaypassMcpServer(store, policy=build_mcp_policy(allowed_roots=[repo]))
    ok_error, ok_payload = _mcp_call(server, "relaypass_submit_decision", {
        "decision_id": "dec-head-ok",
        "decision": "go",
        "expected_head": head[:10],
        "message_body": "approved",
        "idempotency_key": "server-ok",
    })
    assert ok_error is False
    assert ok_payload["status"] == "resolved"
    assert ok_payload["verified_head"] == head
    assert ok_payload["writeback_verified"] is True
    assert len(calls) == 1

    bad_error, bad_payload = _mcp_call(server, "relaypass_submit_decision", {
        "decision_id": "dec-head-bad",
        "decision": "go",
        "expected_head": "0" * 40,
        "message_body": "must not persist",
        "idempotency_key": "server-bad",
    })
    assert bad_error is True
    assert bad_payload["code"] == "head_mismatch"
    assert hub.get_decision("dec-head-bad")["status"] == "pending"
    messages = _call(store, "relaypass_inbox", {"thread_id": thread_id})["messages"]
    assert [message["body"] for message in messages] == ["approved"]


def test_mcp_server_submit_decision_idempotent_replay_skips_cwd_and_head_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    allowed = _init_repo(tmp_path / "allowed" / "repo")
    head = _commit_file(allowed, "a.txt", "one\n")
    outside = _init_repo(tmp_path / "outside" / "repo")
    thread_id = hub.create_thread(title="Replay", cwd=str(outside))["thread_id"]
    hub.request_decision(thread_id, question="Q?", requested_by="impl", decision_id="dec-replay")
    server = RelaypassMcpServer(store, policy=build_mcp_policy(allowed_roots=[allowed]))
    submit_args: dict[str, Any] = {
        "decision_id": "dec-replay",
        "decision": "ship",
        "expected_head": head,
        "cwd": str(allowed),
        "message_body": "approved",
        "idempotency_key": "replay-key",
    }
    first_error, first = _mcp_call(server, "relaypass_submit_decision", submit_args)
    assert first_error is False
    assert first["deduplicated"] is False
    assert first["verified_head"] == head
    assert _commit_file(allowed, "a.txt", "two\n", "advance") != head
    calls: list[str] = []

    def fail_resolve(path: Path) -> str | None:
        calls.append(str(path))
        raise AssertionError("resolve_head must not run on idempotent replay")

    monkeypatch.setattr(mcp_hub_decisions, "resolve_head", fail_resolve)
    replay_args = {key: value for key, value in submit_args.items() if key != "cwd"}
    replay_error, replay = _mcp_call(server, "relaypass_submit_decision", replay_args)
    assert replay_error is False
    assert replay["deduplicated"] is True
    assert replay["writeback_verified"] is True
    assert replay["verified_head"] is None
    assert calls == []
    assert len(_call(store, "relaypass_inbox", {"thread_id": thread_id})["messages"]) == 1


def test_mcp_server_submit_decision_head_drift_during_resolve_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "allowed" / "repo")
    head = _commit_file(repo, "a.txt", "one\n")
    thread_id = hub.create_thread(title="Drift", cwd=str(repo))["thread_id"]
    hub.request_decision(thread_id, question="Q1?", requested_by="impl", decision_id="dec-drift")
    hub.request_decision(thread_id, question="Q2?", requested_by="impl", decision_id="dec-obsolete")
    real_resolve = mcp_hub_decisions.resolve_head
    advanced: list[bool] = []

    def drift_then_resolve(path: Path) -> str | None:
        if not advanced:
            advanced.append(True)
            _commit_file(repo, "a.txt", "two\n", "drift")
        return real_resolve(path)

    monkeypatch.setattr(mcp_hub_decisions, "resolve_head", drift_then_resolve)
    server = RelaypassMcpServer(store, policy=build_mcp_policy(allowed_roots=[repo]))
    is_error, payload = _mcp_call(server, "relaypass_submit_decision", {
        "decision_id": "dec-drift",
        "decision": "ship",
        "expected_head": head,
        "message_body": "must not persist",
        "idempotency_key": "drift-key",
        "cancel_decision_ids": ["dec-obsolete"],
    })
    assert is_error is True
    assert payload["code"] == "head_mismatch"
    assert "HEAD mismatch" in payload["message"]
    assert hub.get_decision("dec-drift")["status"] == "pending"
    assert hub.get_decision("dec-obsolete")["status"] == "pending"
    assert _call(store, "relaypass_inbox", {"thread_id": thread_id})["messages"] == []
    thread = _call(store, "relaypass_thread_get", {"thread_id": thread_id})
    assert thread["state"] == "waiting_decision"
    assert thread["messages_count"] == 0


def test_mcp_server_request_decision_rejects_inherited_thread_cwd_outside_allowed_roots(
    tmp_path: Path,
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    allowed = _init_repo(tmp_path / "allowed" / "repo")
    outside = _init_repo(tmp_path / "outside" / "repo")
    _commit_file(outside, "b.txt", "no\n")
    thread_id = hub.create_thread(title="Outside request", cwd=str(outside))["thread_id"]
    server = RelaypassMcpServer(store, policy=build_mcp_policy(allowed_roots=[allowed]))
    is_error, payload = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Leak?",
    })
    assert is_error is True
    assert payload["code"] == "policy_denied"
    assert hub.list_decisions(thread_id=thread_id) == []
    assert hub.get_thread(thread_id, include_details=False)["state"] == "open"


def test_mcp_server_request_decision_enforces_allowed_roots_on_inherited_thread_job_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    allowed = tmp_path / "allowed" / "repo"
    allowed.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside" / "repo"
    outside.mkdir(parents=True, exist_ok=True)
    outside_job_id = _create_job(
        store,
        job_id="job-outside",
        state="awaiting_review",
        source_cwd=str(outside),
        cwd=str(outside),
    )
    _patch_path(store, outside_job_id).write_text(
        "diff --git a/secret.py b/secret.py\n+SECRET_MARKER\n", encoding="utf-8", newline="\n"
    )
    partial_job_id = _create_job(
        store,
        job_id="job-partial",
        state="awaiting_review",
        source_cwd=str(allowed),
        cwd=str(outside),
    )
    _patch_path(store, partial_job_id).write_text(
        "diff --git a/partial.py b/partial.py\n+PARTIAL_MARKER\n", encoding="utf-8", newline="\n"
    )
    thread_outside = hub.create_thread(title="Outside job", cwd=str(allowed), job_id=outside_job_id)["thread_id"]
    thread_partial = hub.create_thread(title="Partial job", cwd=str(allowed), job_id=partial_job_id)["thread_id"]
    calls: list[dict[str, Any]] = []

    def fail_build(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        raise AssertionError("build_decision_context_packet must not be called")

    monkeypatch.setattr(mcp_hub_decisions, "build_decision_context_packet", fail_build)
    server = RelaypassMcpServer(
        store, policy=build_mcp_policy(allowed_roots=[allowed], tool_profile="full")
    )

    explicit_error, explicit_payload = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": thread_outside,
        "question": "Explicit out-of-root?",
        "job_id": outside_job_id,
    })
    assert explicit_error is True
    assert explicit_payload["code"] == "policy_denied"
    assert calls == []
    assert hub.list_decisions(thread_id=thread_outside) == []

    inherited_error, inherited_payload = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": thread_outside,
        "question": "Inherited out-of-root?",
    })
    assert inherited_error is True
    assert inherited_payload["code"] == "policy_denied"
    assert calls == []
    assert hub.list_decisions(thread_id=thread_outside) == []

    partial_error, partial_payload = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": thread_partial,
        "question": "Inherited partial out-of-root?",
    })
    assert partial_error is True
    assert partial_payload["code"] == "policy_denied"
    assert calls == []
    assert hub.list_decisions(thread_id=thread_partial) == []
    assert hub.get_thread(thread_outside, include_details=False)["state"] == "open"
    assert hub.get_thread(thread_partial, include_details=False)["state"] == "open"


def test_mcp_server_request_decision_allows_in_root_thread_job_id_explicit_and_inherited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    allowed = tmp_path / "allowed" / "repo"
    allowed.mkdir(parents=True, exist_ok=True)
    in_root_job_id = _create_job(
        store,
        job_id="job-inside",
        state="awaiting_review",
        source_cwd=str(allowed),
        cwd=str(allowed),
    )
    _patch_path(store, in_root_job_id).write_text(
        "diff --git a/inside.py b/inside.py\n+INSIDE_MARKER\n", encoding="utf-8", newline="\n"
    )
    thread_id = hub.create_thread(title="Inside job", cwd=str(allowed), job_id=in_root_job_id)["thread_id"]
    calls: list[dict[str, Any]] = []
    real_build = mcp_hub_decisions.build_decision_context_packet

    def spy_build(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(mcp_hub_decisions, "build_decision_context_packet", spy_build)
    server = RelaypassMcpServer(
        store, policy=build_mcp_policy(allowed_roots=[allowed], tool_profile="full")
    )

    explicit_error, explicit = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Explicit in-root?",
        "job_id": in_root_job_id,
    })
    assert explicit_error is False
    assert explicit["job_id"] == in_root_job_id
    assert "INSIDE_MARKER" in explicit["diff_excerpt"]
    assert len(calls) == 1

    inherited_error, inherited = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Inherited in-root?",
    })
    assert inherited_error is False
    assert inherited["job_id"] == in_root_job_id
    assert "INSIDE_MARKER" in inherited["diff_excerpt"]
    assert len(calls) == 2
    assert len(hub.list_decisions(thread_id=thread_id, limit=50)) == 2


def test_mcp_server_request_decision_transient_load_failure_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    allowed = tmp_path / "allowed" / "repo"
    allowed.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside" / "repo"
    outside.mkdir(parents=True, exist_ok=True)
    job_id = _create_job(
        store,
        job_id="job-out-source",
        state="awaiting_review",
        source_cwd=str(outside),
        cwd=str(allowed),
    )
    _patch_path(store, job_id).write_text(
        "diff --git a/leak.py b/leak.py\n+TEST_MARKER\n", encoding="utf-8", newline="\n"
    )
    ticket_thread = hub.create_thread(title="With ticket", cwd=str(allowed), job_id=job_id)["thread_id"]
    hub.request_decision(ticket_thread, question="Old?", requested_by="impl", decision_id="dec-keep")
    open_thread = hub.create_thread(title="Fresh open", cwd=str(allowed), job_id=job_id)["thread_id"]

    real_load_job = store.load_job
    load_calls: list[str] = []
    fail_next = [True]

    def flaky_load_job(target_job_id: str) -> dict[str, Any]:
        load_calls.append(target_job_id)
        if fail_next[0]:
            fail_next[0] = False
            raise OSError("simulated transient read failure")
        return real_load_job(target_job_id)

    monkeypatch.setattr(store, "load_job", flaky_load_job)
    build_calls: list[dict[str, Any]] = []

    def fail_build(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        build_calls.append(kwargs)
        raise AssertionError("build_decision_context_packet must not be called")

    monkeypatch.setattr(mcp_hub_decisions, "build_decision_context_packet", fail_build)
    patch_reads: list[str] = []
    real_read_patch = hub_review._read_patch_text

    def spy_read_patch(path: Path) -> str:
        patch_reads.append(str(path))
        return real_read_patch(path)

    monkeypatch.setattr(hub_review, "_read_patch_text", spy_read_patch)
    server = RelaypassMcpServer(
        store, policy=build_mcp_policy(allowed_roots=[allowed], tool_profile="full")
    )

    ticket_error, ticket_payload = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": ticket_thread,
        "question": "Inherit out-of-root job?",
        "supersede_decision_ids": ["dec-keep"],
    })
    assert ticket_error is True
    assert ticket_payload["code"] == "policy_denied"
    assert len(load_calls) == 1
    assert build_calls == []
    assert patch_reads == []

    load_calls.clear()
    fail_next[0] = True
    open_error, open_payload = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": open_thread,
        "question": "Inherit out-of-root job?",
    })
    assert open_error is True
    assert open_payload["code"] == "policy_denied"
    assert len(load_calls) == 1
    assert build_calls == []
    assert patch_reads == []

    fresh_hub = HubStore(store.root)
    assert fresh_hub.get_decision("dec-keep")["status"] == "pending"
    assert [item["decision_id"] for item in fresh_hub.list_decisions(thread_id=ticket_thread)] == ["dec-keep"]
    assert fresh_hub.list_decisions(thread_id=open_thread) == []
    assert fresh_hub.get_thread(ticket_thread, include_details=False)["state"] == "waiting_decision"
    assert fresh_hub.get_thread(open_thread, include_details=False)["state"] == "open"


def test_mcp_server_request_decision_single_read_job_roots_positive_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    allowed = tmp_path / "allowed" / "repo"
    allowed.mkdir(parents=True, exist_ok=True)
    job_id = _create_job(
        store,
        job_id="job-in-root",
        state="awaiting_review",
        source_cwd=str(allowed),
        cwd=str(allowed),
    )
    _patch_path(store, job_id).write_text(
        "diff --git a/ok.py b/ok.py\n+IN_ROOT_OK\n", encoding="utf-8", newline="\n"
    )
    thread_id = hub.create_thread(title="In root", cwd=str(allowed), job_id=job_id)["thread_id"]
    real_load_job = store.load_job
    load_calls: list[str] = []

    def spy_load_job(target_job_id: str) -> dict[str, Any]:
        load_calls.append(target_job_id)
        return real_load_job(target_job_id)

    monkeypatch.setattr(store, "load_job", spy_load_job)
    server = RelaypassMcpServer(
        store, policy=build_mcp_policy(allowed_roots=[allowed], tool_profile="full")
    )
    is_error, payload = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Inherit in-root job?",
    })
    assert is_error is False
    assert "IN_ROOT_OK" in payload["diff_excerpt"]
    assert load_calls == [job_id]


def test_mcp_server_request_decision_missing_job_roots_fails_closed(
    tmp_path: Path,
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    allowed = tmp_path / "allowed" / "repo"
    allowed.mkdir(parents=True, exist_ok=True)
    job_id = _create_job(
        store,
        job_id="job-no-cwds",
        state="awaiting_review",
        source_cwd=None,
        cwd=None,
    )
    _patch_path(store, job_id).write_text(
        "diff --git a/none.py b/none.py\n+NO_ROOTS_MARKER\n", encoding="utf-8", newline="\n"
    )
    thread_id = hub.create_thread(title="No cwds", cwd=str(allowed), job_id=job_id)["thread_id"]
    server = RelaypassMcpServer(
        store, policy=build_mcp_policy(allowed_roots=[allowed], tool_profile="full")
    )
    is_error, payload = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Inherit job without roots?",
    })
    assert is_error is True
    assert payload["code"] == "policy_denied"
    assert hub.list_decisions(thread_id=thread_id) == []
    assert hub.get_thread(thread_id, include_details=False)["state"] == "open"

    missing_error, missing_payload = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Explicit missing job?",
        "job_id": "job-does-not-exist",
    })
    assert missing_error is True
    assert missing_payload["code"] == "policy_denied"
    assert hub.list_decisions(thread_id=thread_id) == []


def test_thread_get_decision_summary_uses_full_thread_latest_resolved(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    thread_id = _call(store, "relaypass_thread_create", {"title": "Many resolved"})["thread_id"]
    for index in range(51):
        hub.request_decision(
            thread_id, question=f"Q{index}?", requested_by="impl", decision_id=f"dec-{index:03d}"
        )
    for index in range(1, 51):
        hub.submit_decision(f"dec-{index:03d}", decision="yes", decided_by="human")
    hub.submit_decision("dec-000", decision="yes", decided_by="human")
    with hub._connect(write=True) as conn:
        conn.execute(
            "UPDATE decisions SET resolved_at='2099-01-01T00:00:00+00:00' "
            "WHERE thread_id=? AND decision_id<>'dec-000'",
            (thread_id,),
        )
        conn.execute(
            "UPDATE decisions SET resolved_at='2099-01-02T00:00:00+00:00' "
            "WHERE decision_id='dec-000'"
        )
    detail = _call(store, "relaypass_thread_get", {"thread_id": thread_id})
    summary = detail["decision_summary"]
    assert summary["latest_resolved_decision"]["decision_id"] == "dec-000"
    assert summary["pending_count"] == 0
    assert summary["pending_decision_ids"] == []
    assert summary["pending_decision_ids_truncated"] is False

    with hub._connect(write=True) as conn:
        conn.execute(
            "UPDATE decisions SET resolved_at='2099-01-03T00:00:00+00:00' "
            "WHERE decision_id IN ('dec-010', 'dec-020')"
        )
    tied = _call(store, "relaypass_thread_get", {"thread_id": thread_id})
    assert tied["decision_summary"]["latest_resolved_decision"]["decision_id"] == "dec-020"


def test_thread_get_decision_summary_signals_pending_truncation(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    thread_id = _call(store, "relaypass_thread_create", {"title": "Many pending"})["thread_id"]
    for index in range(51):
        hub.request_decision(
            thread_id, question=f"Q{index}?", requested_by="impl", decision_id=f"dec-{index:03d}"
        )
    detail = _call(store, "relaypass_thread_get", {"thread_id": thread_id})
    summary = detail["decision_summary"]
    assert summary["pending_count"] == 51
    assert len(summary["pending_decision_ids"]) == 50
    assert summary["pending_decision_ids_truncated"] is True

    small_thread = _call(store, "relaypass_thread_create", {"title": "Few pending"})["thread_id"]
    for index in range(2):
        hub.request_decision(
            small_thread, question=f"Q{index}?", requested_by="impl", decision_id=f"dec-small-{index}"
        )
    small = _call(store, "relaypass_thread_get", {"thread_id": small_thread})
    small_summary = small["decision_summary"]
    assert small_summary["pending_count"] == 2
    assert len(small_summary["pending_decision_ids"]) == 2
    assert small_summary["pending_decision_ids_truncated"] is False


# ---------------------------------------------------------------------------
# Path-scoped atomic decision writeback
# ---------------------------------------------------------------------------

_SCOPED_FILES = (
    "scripts/format_grid.py",
    "tests/test_format_grid.py",
    "docs/notes.md",
)


def _write_files(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _scoped_thread(store: Any, repo: Path, title: str) -> str:
    return _call(store, "relaypass_thread_create", {"title": title, "cwd": str(repo)})["thread_id"]


def _request_scoped_ticket(
    store: Any,
    thread_id: str,
    decision_id: str,
    *,
    head1: str,
    scope_paths: list[str] | tuple[str, ...],
) -> dict[str, Any]:
    return _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": f"{decision_id}?",
        "auto_context": False,
        "decision_id": decision_id,
        "review_target": head1[:7],
        "scope_paths": list(scope_paths),
    })


def _pending_pair(
    store: Any,
    cwd: Path | None,
    prefix: str,
    *,
    target_request: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    thread_args: dict[str, Any] = {"title": f"Pair {prefix}"}
    if cwd is not None:
        thread_args["cwd"] = str(cwd)
    thread_id = _call(store, "relaypass_thread_create", thread_args)["thread_id"]
    target_args: dict[str, Any] = {
        "thread_id": thread_id,
        "question": f"{prefix} target?",
        "auto_context": False,
        "decision_id": f"dec-{prefix}-target",
    }
    if target_request:
        target_args.update(target_request)
    target = _call(store, "relaypass_request_decision", target_args)
    obsolete = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": f"{prefix} obsolete?",
        "auto_context": False,
        "decision_id": f"dec-{prefix}-obsolete",
    })
    return thread_id, target["decision_id"], obsolete["decision_id"]


def _assert_submit_fail_closed(
    store: Any,
    hub: HubStore,
    thread_id: str,
    decision_id: str,
    obsolete_id: str,
    submit_args: dict[str, Any],
    expected_code: str,
) -> RelayError:
    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_submit_decision", {
            "decision_id": decision_id,
            "decision": "approve",
            "message_body": "must not persist",
            "idempotency_key": f"fail-{decision_id}",
            "cancel_decision_ids": [obsolete_id],
            **submit_args,
        })
    assert exc.value.code == expected_code
    assert hub.get_decision(decision_id)["status"] == "pending"
    assert hub.get_decision(obsolete_id)["status"] == "pending"
    assert _call(store, "relaypass_inbox", {"thread_id": thread_id})["messages"] == []
    thread = _call(store, "relaypass_thread_get", {"thread_id": thread_id})
    assert thread["state"] == "waiting_decision"
    assert thread["messages_count"] == 0
    return exc.value


def test_request_decision_scoped_outputs_and_allowed_roots_enforcement(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "repo")
    _write_files(repo, {"scripts/a.py": "print('a')\n", "b.py": "print('b')\n"})
    head = _commit_all(repo, "initial")
    thread_id = _scoped_thread(store, repo, "Scoped request")
    requested = _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Scoped?",
        "auto_context": False,
        "decision_id": "dec-scoped",
        "review_target": head[:7],
        "scope_paths": ["scripts\\a.py", "./b.py"],
    })
    assert requested["review_target"] == head
    assert requested["scope_paths"] == ["scripts/a.py", "b.py"]
    assert requested["handoff_prompt"] == (
        f"Process pending relaypass decision dec-scoped (thread {thread_id}) via MCP."
    )
    prompt = requested["review_prompt"]
    assert f"review_target={head}" in prompt
    assert "scope_paths" in prompt
    assert "scripts/a.py" in prompt and "b.py" in prompt
    persisted = hub.get_decision("dec-scoped")
    assert persisted["review_target"] == head
    assert persisted["scope_paths"] == ["scripts/a.py", "b.py"]

    allowed = _init_repo(tmp_path / "allowed")
    outside = _init_repo(tmp_path / "outside")
    outside_head = _commit_file(outside, "outside.py", "secret\n")
    server = RelaypassMcpServer(store, policy=build_mcp_policy(allowed_roots=[allowed]))

    explicit_thread = hub.create_thread(title="Explicit cwd", cwd=str(allowed))["thread_id"]
    is_error, payload = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": explicit_thread,
        "question": "Explicit out-of-root?",
        "auto_context": False,
        "cwd": str(outside),
        "review_target": outside_head[:7],
    })
    assert is_error is True
    assert payload["code"] == "policy_denied"
    assert hub.list_decisions(thread_id=explicit_thread) == []
    explicit_scope_error, explicit_scope_payload = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": explicit_thread,
        "question": "Explicit scope_paths out-of-root?",
        "auto_context": False,
        "cwd": str(outside),
        "scope_paths": ["outside.py"],
    })
    assert explicit_scope_error is True
    assert explicit_scope_payload["code"] == "policy_denied"
    assert hub.list_decisions(thread_id=explicit_thread) == []
    assert hub.get_thread(explicit_thread, include_details=False)["state"] == "open"

    inherited_thread = hub.create_thread(title="Inherited cwd", cwd=str(outside))["thread_id"]
    inherited_error, inherited_payload = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": inherited_thread,
        "question": "Inherited out-of-root?",
        "auto_context": False,
        "scope_paths": ["outside.py"],
    })
    assert inherited_error is True
    assert inherited_payload["code"] == "policy_denied"
    assert hub.list_decisions(thread_id=inherited_thread) == []
    inherited_target_error, inherited_target_payload = _mcp_call(server, "relaypass_request_decision", {
        "thread_id": inherited_thread,
        "question": "Inherited review_target out-of-root?",
        "auto_context": False,
        "review_target": outside_head[:7],
    })
    assert inherited_target_error is True
    assert inherited_target_payload["code"] == "policy_denied"
    assert hub.list_decisions(thread_id=inherited_thread) == []
    assert hub.get_thread(inherited_thread, include_details=False)["state"] == "open"


def _concurrent_repo(tmp_path: Path, name: str = "concurrent_repo") -> tuple[Path, str, str]:
    repo = _init_repo(tmp_path / name)
    _write_files(repo, {
        "scripts/format_grid.py": "def format_grid():\n    return []\n",
        "tests/test_format_grid.py": "def test_grid():\n    assert True\n",
        "docs/notes.md": "# Notes\n",
        "README.md": "# repo\n",
    })
    head1 = _commit_all(repo, "scoped review target")
    _write_files(repo, {"worker_pool/train.py": "print('train')\n"})
    head2 = _commit_all(repo, "unrelated commit")
    (repo / "README.md").write_text("dirty unrelated tracked file\n", encoding="utf-8", newline="\n")
    (repo / "scratch.tmp").write_text("scratch\n", encoding="utf-8", newline="\n")
    return repo, head1, head2


def test_scoped_writeback_positive_controls_concurrent_repo(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo, head1, head2 = _concurrent_repo(tmp_path)
    scope = list(_SCOPED_FILES)

    thread_id = _scoped_thread(store, repo, "Concurrent repo")

    # (a) ticket-pinned + legacy caller passing only expected_head
    ticket_a = _request_scoped_ticket(store, thread_id, "dec-legacy", head1=head1, scope_paths=scope)
    assert ticket_a["review_target"] == head1
    assert ticket_a["scope_paths"] == scope
    resolved_a = _call(store, "relaypass_submit_decision", {
        "decision_id": "dec-legacy",
        "decision": "approve",
        "expected_head": head1[:7],
        "message_body": "Approved scoped writeback",
        "idempotency_key": "legacy-key",
    })
    assert resolved_a["status"] == "resolved"
    assert resolved_a["writeback_verified"] is True
    assert resolved_a["head_verification_mode"] == "scoped_zero_diff"
    assert resolved_a["verified_head"] == head2
    assert resolved_a["verified_review_target"] == head1
    assert resolved_a["verified_scope_paths"] == scope
    assert resolved_a["message"]["body"] == "Approved scoped writeback"
    inbox = _call(store, "relaypass_inbox", {"thread_id": thread_id})["messages"]
    assert [m["body"] for m in inbox] == ["Approved scoped writeback"]
    assert hub.get_decision("dec-legacy")["status"] == "resolved"

    # (b) split caller passing review_target + expected_head + scope_paths
    _call(store, "relaypass_request_decision", {
        "thread_id": thread_id, "question": "Split?", "auto_context": False, "decision_id": "dec-split",
    })
    resolved_b = _call(store, "relaypass_submit_decision", {
        "decision_id": "dec-split",
        "decision": "approve",
        "expected_head": head2[:7],
        "review_target": head1[:7],
        "scope_paths": scope,
    })
    assert resolved_b["head_verification_mode"] == "scoped_zero_diff"
    assert resolved_b["verified_head"] == head2
    assert resolved_b["verified_review_target"] == head1

    # (c) race-free caller passing review_target + scope_paths without expected_head
    _call(store, "relaypass_request_decision", {
        "thread_id": thread_id, "question": "Race-free?", "auto_context": False, "decision_id": "dec-racefree",
    })
    resolved_c = _call(store, "relaypass_submit_decision", {
        "decision_id": "dec-racefree",
        "decision": "approve",
        "review_target": head1[:7],
        "scope_paths": scope,
    })
    assert resolved_c["head_verification_mode"] == "scoped_zero_diff"
    assert resolved_c["verified_head"] == head2
    assert resolved_c["verified_review_target"] == head1

    # (d) ticket-pinned automatic verification with all refs omitted by caller
    _request_scoped_ticket(store, thread_id, "dec-auto", head1=head1, scope_paths=scope)
    resolved_d = _call(store, "relaypass_submit_decision", {
        "decision_id": "dec-auto", "decision": "approve",
    })
    assert resolved_d["head_verification_mode"] == "scoped_zero_diff"
    assert resolved_d["verified_head"] == head2
    assert resolved_d["verified_review_target"] == head1

    # (e) ad-hoc scoped submit on an unscoped ticket
    _call(store, "relaypass_request_decision", {
        "thread_id": thread_id, "question": "Ad-hoc?", "auto_context": False, "decision_id": "dec-adhoc",
    })
    resolved_e = _call(store, "relaypass_submit_decision", {
        "decision_id": "dec-adhoc",
        "decision": "approve",
        "expected_head": head1[:7],
        "scope_paths": scope,
    })
    assert resolved_e["head_verification_mode"] == "scoped_zero_diff"
    assert resolved_e["verified_head"] == head2
    assert resolved_e["verified_review_target"] == head1

    # (f) exact HEAD match
    exact_repo = _init_repo(tmp_path / "exact_repo")
    _write_files(exact_repo, {
        "scripts/format_grid.py": "def format_grid():\n    return []\n",
        "tests/test_format_grid.py": "def test_grid():\n    assert True\n",
        "docs/notes.md": "# Notes\n",
    })
    exact_head = _commit_all(exact_repo, "exact target")
    exact_thread = _scoped_thread(store, exact_repo, "Exact head")
    _request_scoped_ticket(store, exact_thread, "dec-exact", head1=exact_head, scope_paths=scope)
    resolved_f = _call(store, "relaypass_submit_decision", {
        "decision_id": "dec-exact", "decision": "approve",
    })
    assert resolved_f["head_verification_mode"] == "exact_head"
    assert resolved_f["verified_head"] == exact_head
    assert resolved_f["verified_review_target"] == exact_head
    assert resolved_f["verified_scope_paths"] == scope

    # (g) widening caller scope_paths to a parent directory covering the ticket scope
    widen_thread = _scoped_thread(store, repo, "Widen scope")
    _request_scoped_ticket(
        store, widen_thread, "dec-widen", head1=head1, scope_paths=["scripts/format_grid.py"]
    )
    resolved_g = _call(store, "relaypass_submit_decision", {
        "decision_id": "dec-widen",
        "decision": "approve",
        "scope_paths": ["scripts"],
    })
    assert resolved_g["head_verification_mode"] == "scoped_zero_diff"
    assert resolved_g["verified_head"] == head2
    assert resolved_g["verified_review_target"] == head1
    assert resolved_g["verified_scope_paths"] == ["scripts"]


def test_scoped_writeback_directory_scope_positive_and_fail_closed(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "dir_repo")
    _write_files(repo, {
        "scripts/worker_pool/train.py": "print('v1')\n",
        "README.md": "base\n",
    })
    head1 = _commit_all(repo, "target")
    _write_files(repo, {"docs/unrelated.md": "unrelated\n"})
    head2 = _commit_all(repo, "unrelated commit")
    thread_id = _scoped_thread(store, repo, "Directory scope")
    _request_scoped_ticket(
        store, thread_id, "dec-dir-ok", head1=head1, scope_paths=["scripts/worker_pool"]
    )
    resolved = _call(store, "relaypass_submit_decision", {
        "decision_id": "dec-dir-ok",
        "decision": "approve",
        "expected_head": head1[:7],
    })
    assert resolved["head_verification_mode"] == "scoped_zero_diff"
    assert resolved["verified_head"] == head2
    assert resolved["verified_review_target"] == head1
    assert resolved["verified_scope_paths"] == ["scripts/worker_pool"]

    rogue = repo / "scripts" / "worker_pool" / "rogue.py"
    rogue.write_text("print('rogue')\n", encoding="utf-8", newline="\n")
    tid, target_id, obsolete_id = _pending_pair(store, repo, "dir-rogue")
    exc = _assert_submit_fail_closed(
        store, hub, tid, target_id, obsolete_id,
        {"review_target": head1[:7], "scope_paths": ["scripts/worker_pool"]},
        "head_mismatch",
    )
    assert exc.details["dirty_scope_paths"] == ["scripts/worker_pool/rogue.py"]
    rogue.unlink()

    (repo / "scripts" / "worker_pool" / "train.py").write_text(
        "print('v2')\n", encoding="utf-8", newline="\n"
    )
    head3 = _commit_all(repo, "scoped directory change")
    assert head3 != head2
    tid, target_id, obsolete_id = _pending_pair(store, repo, "dir-drift")
    exc = _assert_submit_fail_closed(
        store, hub, tid, target_id, obsolete_id,
        {"review_target": head1[:7], "scope_paths": ["scripts/worker_pool"]},
        "head_mismatch",
    )
    assert exc.details["drifted_scope_paths"] == ["scripts/worker_pool/train.py"]


def test_scoped_writeback_deleted_file_scope_positive_and_fail_closed(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "deleted_repo")
    _write_files(repo, {"old.py": "print('old')\n", "keep.py": "print('keep')\n"})
    base = _commit_all(repo, "base adds old.py")
    (repo / "old.py").unlink()
    target_commit = _commit_all(repo, "target removes old.py")
    assert target_commit != base
    _write_files(repo, {"unrelated.py": "print('unrelated')\n"})
    head2 = _commit_all(repo, "unrelated commit")

    thread_id = _scoped_thread(store, repo, "Deleted scope")
    _request_scoped_ticket(
        store, thread_id, "dec-deleted-ok", head1=target_commit, scope_paths=["old.py"]
    )
    resolved = _call(store, "relaypass_submit_decision", {
        "decision_id": "dec-deleted-ok",
        "decision": "approve",
    })
    assert resolved["head_verification_mode"] == "scoped_zero_diff"
    assert resolved["verified_head"] == head2
    assert resolved["verified_review_target"] == target_commit
    assert resolved["verified_scope_paths"] == ["old.py"]

    _write_files(repo, {"old.py": "print('old again')\n"})
    head3 = _commit_all(repo, "re-add old.py")
    assert head3 != head2
    tid, target_id, obsolete_id = _pending_pair(store, repo, "deleted-drift")
    exc = _assert_submit_fail_closed(
        store, hub, tid, target_id, obsolete_id,
        {"review_target": target_commit[:7], "scope_paths": ["old.py"]},
        "head_mismatch",
    )
    assert exc.details["drifted_scope_paths"] == ["old.py"]


def test_scoped_writeback_fails_closed_when_scoped_file_changes_in_head(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "head_drift_repo")
    _write_files(repo, {"scoped/a.py": "v1\n", "other.txt": "x\n"})
    head1 = _commit_all(repo, "target")
    _write_files(repo, {"scoped/a.py": "v2\n"})
    _commit_all(repo, "scoped change")
    thread_id, target_id, obsolete_id = _pending_pair(store, repo, "head-drift")
    exc = _assert_submit_fail_closed(
        store, hub, thread_id, target_id, obsolete_id,
        {"review_target": head1[:7], "scope_paths": ["scoped/a.py"]},
        "head_mismatch",
    )
    assert exc.details["drifted_scope_paths"] == ["scoped/a.py"]


def test_scoped_writeback_fails_closed_on_staged_and_unstaged_scope_changes(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "dirty_repo")
    _write_files(repo, {"scoped/a.py": "v1\n", "other.txt": "base\n"})
    head1 = _commit_all(repo, "target")
    _write_files(repo, {"other.txt": "advanced\n"})
    head2 = _commit_all(repo, "unrelated commit")

    (repo / "scoped" / "a.py").write_text("staged change\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "scoped/a.py")
    thread_id, target_id, obsolete_id = _pending_pair(store, repo, "staged")
    exc = _assert_submit_fail_closed(
        store, hub, thread_id, target_id, obsolete_id,
        {"review_target": head1[:7], "scope_paths": ["scoped/a.py"]},
        "head_mismatch",
    )
    assert exc.details["dirty_scope_paths"] == ["scoped/a.py"]

    _git(repo, "reset", "--hard", head2)
    (repo / "scoped" / "a.py").write_text("unstaged change\n", encoding="utf-8", newline="\n")
    thread_id, target_id, obsolete_id = _pending_pair(store, repo, "unstaged")
    exc = _assert_submit_fail_closed(
        store, hub, thread_id, target_id, obsolete_id,
        {"review_target": head1[:7], "scope_paths": ["scoped/a.py"]},
        "head_mismatch",
    )
    assert exc.details["dirty_scope_paths"] == ["scoped/a.py"]


def test_scoped_writeback_fails_closed_on_diverged_history(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "diverged_repo")
    _write_files(repo, {"scoped/a.py": "v1\n"})
    head1 = _commit_all(repo, "initial")
    _write_files(repo, {"other.txt": "advance\n"})
    head2 = _commit_all(repo, "advance")
    thread_id = _scoped_thread(store, repo, "Reset target")
    _request_scoped_ticket(
        store, thread_id, "dec-reset-target", head1=head2, scope_paths=["scoped/a.py"]
    )
    _call(store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Reset obsolete?",
        "auto_context": False,
        "decision_id": "dec-reset-obsolete",
    })
    _git(repo, "reset", "--hard", head1)
    exc = _assert_submit_fail_closed(
        store, hub, thread_id, "dec-reset-target", "dec-reset-obsolete", {}, "head_mismatch",
    )
    assert exc.details["is_ancestor"] is False


def test_scoped_writeback_fails_closed_on_untracked_scope_and_narrowed_scope(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "scope_repo")
    _write_files(repo, {
        "scripts/format_grid.py": "print('grid')\n",
        "tests/test_format_grid.py": "def test_grid():\n    assert True\n",
    })
    head1 = _commit_all(repo, "target")
    _write_files(repo, {"other.txt": "advance\n"})
    _commit_all(repo, "unrelated commit")

    thread_id, target_id, obsolete_id = _pending_pair(store, repo, "typo")
    exc = _assert_submit_fail_closed(
        store, hub, thread_id, target_id, obsolete_id,
        {"review_target": head1[:7], "scope_paths": ["script/format_grid.py"]},
        "invalid_args",
    )
    assert exc.details["missing_scope_paths"] == ["script/format_grid.py"]

    thread_id, target_id, obsolete_id = _pending_pair(
        store, repo, "narrow",
        target_request={
            "review_target": head1[:7],
            "scope_paths": ["scripts/format_grid.py", "tests/test_format_grid.py"],
        },
    )
    exc = _assert_submit_fail_closed(
        store, hub, thread_id, target_id, obsolete_id,
        {"scope_paths": ["scripts/format_grid.py"]},
        "scope_mismatch",
    )
    assert exc.details["missing_scope_paths"] == ["tests/test_format_grid.py"]
    assert exc.details["ticket_scope_paths"] == [
        "scripts/format_grid.py", "tests/test_format_grid.py",
    ]


def test_scoped_writeback_fails_closed_on_conflicting_refs_and_missing_ref(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "ref_repo")
    _write_files(repo, {"scoped/a.py": "v1\n"})
    head1 = _commit_all(repo, "target")
    _write_files(repo, {"b.txt": "b\n"})
    head2 = _commit_all(repo, "advance one")

    # conflicting caller review_target vs ticket-pinned review_target
    thread_id, target_id, obsolete_id = _pending_pair(
        store, repo, "conflict",
        target_request={"review_target": head1[:7], "scope_paths": ["scoped/a.py"]},
    )
    exc = _assert_submit_fail_closed(
        store, hub, thread_id, target_id, obsolete_id,
        {"review_target": head2[:7]},
        "head_mismatch",
    )
    assert "review_target mismatch" in exc.message

    # review_target != expected_head without scope_paths
    thread_id, target_id, obsolete_id = _pending_pair(store, repo, "nor-scope")
    exc = _assert_submit_fail_closed(
        store, hub, thread_id, target_id, obsolete_id,
        {"expected_head": head2[:7], "review_target": head1[:7]},
        "head_mismatch",
    )
    assert "without scope_paths" in exc.message

    # scope_paths without any commit ref on ticket or call
    thread_id, target_id, obsolete_id = _pending_pair(store, repo, "no-ref")
    exc = _assert_submit_fail_closed(
        store, hub, thread_id, target_id, obsolete_id,
        {"scope_paths": ["scoped/a.py"]},
        "invalid_args",
    )
    assert exc.message == "scope_paths requires review_target or expected_head"

    # explicit expected_head=head2 when live HEAD moved further to head3
    _write_files(repo, {"c.txt": "c\n"})
    head3 = _commit_all(repo, "advance two")
    thread_id, target_id, obsolete_id = _pending_pair(store, repo, "stale-head")
    exc = _assert_submit_fail_closed(
        store, hub, thread_id, target_id, obsolete_id,
        {"review_target": head1[:7], "expected_head": head2[:7], "scope_paths": ["scoped/a.py"]},
        "head_mismatch",
    )
    assert exc.message == f"HEAD mismatch: expected {head2[:7]}, actual {head3}"
    assert exc.details["expected_head"] == head2[:7]
    assert exc.details["actual_head"] == head3
    assert exc.details["is_ancestor"] is True
    assert "scoped/a.py" not in exc.details["changed_paths"]


def test_scoped_writeback_rejects_path_traversal_scope(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "traversal_repo")
    _write_files(repo, {"scoped/a.py": "v1\n"})
    head1 = _commit_all(repo, "target")
    thread_id, target_id, obsolete_id = _pending_pair(store, repo, "traversal")
    exc = _assert_submit_fail_closed(
        store, hub, thread_id, target_id, obsolete_id,
        {"review_target": head1[:7], "scope_paths": ["../escape.py"]},
        "invalid_args",
    )
    assert "scope_paths" in exc.message


def test_scoped_writeback_rejects_symlink_escape_scope(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "symlink_repo")
    _write_files(repo, {"scoped/a.py": "v1\n"})
    head1 = _commit_all(repo, "target")
    outside_file = tmp_path / "outside_secret.py"
    outside_file.write_text("secret\n", encoding="utf-8", newline="\n")
    link = repo / "escape.py"
    try:
        os.symlink(outside_file, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not permitted on this platform")
    thread_id, target_id, obsolete_id = _pending_pair(store, repo, "symlink")
    exc = _assert_submit_fail_closed(
        store, hub, thread_id, target_id, obsolete_id,
        {"review_target": head1[:7], "scope_paths": ["escape.py"]},
        "unsafe_path",
    )
    assert "escape.py" in exc.message


def test_legacy_unscoped_head_mismatch_preserves_message_and_details(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "legacy_repo")
    stale_head = _commit_file(repo, "f.txt", "one\n")
    thread_id, target_id, obsolete_id = _pending_pair(store, repo, "legacy")
    new_head = _commit_file(repo, "f.txt", "two\n", "advance")
    assert new_head != stale_head
    exc = _assert_submit_fail_closed(
        store, hub, thread_id, target_id, obsolete_id,
        {"expected_head": stale_head},
        "head_mismatch",
    )
    assert exc.message == f"HEAD mismatch: expected {stale_head}, actual {new_head}"
    details = exc.details
    assert details["expected_head"] == stale_head
    assert details["actual_head"] == new_head
    assert details["is_ancestor"] is True
    assert details["changed_paths"] == ["f.txt"]
    assert details["changed_paths_truncated"] is False
    assert details["review_target"] is None


def test_scoped_writeback_idempotent_replay_skips_git_checks_after_drift(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    repo = _init_repo(tmp_path / "replay_repo")
    _write_files(repo, {"scripts/a.py": "v1\n"})
    head1 = _commit_all(repo, "target")
    _write_files(repo, {"other.txt": "x\n"})
    head2 = _commit_all(repo, "unrelated")
    thread_id = _scoped_thread(store, repo, "Replay scoped")
    _request_scoped_ticket(
        store, thread_id, "dec-replay-scoped", head1=head1, scope_paths=["scripts/a.py"]
    )
    submit_args: dict[str, Any] = {
        "decision_id": "dec-replay-scoped",
        "decision": "approve",
        "expected_head": head1[:7],
        "message_body": "approved scoped",
        "idempotency_key": "scoped-replay-key",
    }
    first = _call(store, "relaypass_submit_decision", submit_args)
    assert first["deduplicated"] is False
    assert first["writeback_verified"] is True
    assert first["head_verification_mode"] == "scoped_zero_diff"
    assert first["verified_head"] == head2
    assert first["verified_review_target"] == head1
    assert first["verified_scope_paths"] == ["scripts/a.py"]

    _write_files(repo, {"scripts/a.py": "v2\n"})
    _commit_all(repo, "scope drift")
    replay = _call(store, "relaypass_submit_decision", submit_args)
    assert replay["deduplicated"] is True
    assert replay["writeback_verified"] is True
    assert replay["verified_head"] is None
    assert replay["verified_review_target"] is None
    assert replay["head_verification_mode"] is None
    assert replay["verified_scope_paths"] == []
    assert replay["message_id"] == first["message_id"]


def test_scoped_writeback_detects_submodule_drift_despite_ignore_config(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    repo = _init_repo(tmp_path / "super_repo")
    sub = _init_repo(repo / "vendor" / "sub")
    sub1 = _commit_file(sub, "lib.py", "v1\n", "sub v1")
    _git(repo, "config", "diff.ignoreSubmodules", "all")
    _write_files(repo, {
        ".gitmodules": '[submodule "vendor/sub"]\n\tpath = vendor/sub\n\turl = ./vendor/sub\n\tignore = all\n',
        "app.py": "ok\n",
    })
    _git(repo, "add", ".gitmodules", "app.py")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sub1},vendor/sub")
    _git(repo, "commit", "-q", "-m", "add submodule")
    head1 = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _write_files(repo, {"unrelated.txt": "other\n"})
    _git(repo, "add", "unrelated.txt")
    _git(repo, "commit", "-q", "-m", "unrelated")
    head_unrelated = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Clean submodule across unrelated commit succeeds.
    ok_thread = _scoped_thread(store, repo, "Sub clean")
    _request_scoped_ticket(
        store, ok_thread, "dec-sub-clean", head1=head1, scope_paths=["vendor/sub"]
    )
    resolved = _call(store, "relaypass_submit_decision", {
        "decision_id": "dec-sub-clean",
        "decision": "approve",
        "review_target": head1[:7],
        "scope_paths": ["vendor/sub"],
    })
    assert resolved["writeback_verified"] is True
    assert resolved["head_verification_mode"] == "scoped_zero_diff"
    assert resolved["verified_head"] == head_unrelated

    # Dirty submodule (new commit in working submodule, not committed in superproject) fails closed.
    dirty_thread, dirty_target, dirty_obs = _pending_pair(
        store, repo, "sub-dirty",
        target_request={"review_target": head1[:7], "scope_paths": ["vendor/sub"]},
    )
    sub2 = _commit_file(sub, "lib.py", "v2\n", "sub v2")
    assert sub2 != sub1
    exc_dirty = _assert_submit_fail_closed(
        store, hub, dirty_thread, dirty_target, dirty_obs,
        {"review_target": head1[:7], "scope_paths": ["vendor/sub"]},
        "head_mismatch",
    )
    assert exc_dirty.details["dirty_scope_paths"] == ["vendor/sub"]

    # Committed submodule pointer bump in superproject fails closed despite ignore=all.
    _git(repo, "update-index", "--cacheinfo", f"160000,{sub2},vendor/sub")
    _git(repo, "commit", "-q", "-m", "bump submodule")
    exc_drift = _assert_submit_fail_closed(
        store, hub, dirty_thread, dirty_target, dirty_obs,
        {"review_target": head1[:7], "scope_paths": ["vendor/sub"]},
        "head_mismatch",
    )
    assert exc_drift.details["drifted_scope_paths"] == ["vendor/sub"]
