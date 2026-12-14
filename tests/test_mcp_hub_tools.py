"""Tests for Collaboration Hub & External Reviewer MCP tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from relaypass.core import RelayError, utc_now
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
from relaypass.mcp_policy import McpPolicy, check_tool_policy
from relaypass.store import JobStore

# Synthetic key assembled at runtime so static secret scanners never flag this file.
_AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"


def _job_store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "state")


def _hub(store: JobStore) -> HubStore:
    return HubStore(store.root)


def _spec_map() -> dict[str, Any]:
    return {spec[0]: spec for spec in build_hub_tool_specs()}


def _call(store: JobStore, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    _name, _desc, properties, required, handler = _spec_map()[name]
    raw = arguments or {}
    filled: dict[str, Any] = {}
    for key, value in raw.items():
        if key in properties and value is not None:
            filled[key] = value
    for key, prop in properties.items():
        extra = prop[2] if len(prop) > 2 else {}
        filled.setdefault(key, extra.get("default"))
    for key in required:
        if filled.get(key) is None:
            raise RelayError("invalid_args", f"{name}: missing required argument(s) {[key]}")
    return handler(store, filled)


def _create_job(
    store: JobStore,
    *,
    job_id: str = "job-test-1",
    state: str = "awaiting_review",
    **extra: Any,
) -> str:
    job: dict[str, Any] = {
        "job_id": job_id,
        "state": state,
        "cwd": str(store.root),
        "role": "worker",
        "backend": "fake",
        "model": "model-a",
        "created_at": utc_now(),
        "updated_at": utc_now(),
    }
    job.update(extra)
    store.create_job(job)
    return job_id


def _patch_path(store: JobStore, job_id: str) -> Path:
    path = store.job_dir(job_id) / "changes.patch"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# Specs & exports
# ---------------------------------------------------------------------------


def test_build_hub_tool_specs_structure_and_exports() -> None:
    specs = build_hub_tool_specs()
    assert len(specs) == 13
    names = [spec[0] for spec in specs]
    assert len(set(names)) == 13
    assert set(names) == HUB_TOOL_NAMES
    assert len(HUB_TOOL_NAMES) == 13
    assert HUB_READ_ONLY_TOOLS == frozenset({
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


# ---------------------------------------------------------------------------
# External reviewer bridge
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("finding", ["P1: missing null check", "P0: auth bypass", "P2: timeout race"])
def test_submit_review_rejects_contradictory_pass_fail_closed(tmp_path: Path, finding: str) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    job_id = _create_job(store, job_id="job-review-1", state="awaiting_review")
    thread_id = _call(store, "relaypass_thread_create", {
        "title": "Review",
        "job_id": job_id,
    })["thread_id"]

    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_submit_review", {
            "job_id": job_id,
            "verdict": "PASS",
            "summary": "Looks fine",
            "findings": [finding],
            "thread_id": thread_id,
        })
    assert exc.value.code == "contradictory_review_verdict"
    assert hub.list_external_reviews() == []
    assert store.load_job(job_id)["state"] == "awaiting_review"
    assert not (store.job_dir(job_id) / "events.jsonl").exists()
    assert hub.get_thread(thread_id, include_details=False)["state"] == "open"


def test_submit_review_orphan_prevention_checks_target_before_write(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    awaiting_job = _create_job(store, job_id="job-awaiting", state="awaiting_review")
    running_job = _create_job(store, job_id="job-running", state="running")
    terminal_jobs = [
        _create_job(store, job_id=f"job-{state}", state=state)
        for state in ("accepted", "reverted", "cancelled")
    ]
    thread_id = _call(store, "relaypass_thread_create", {"title": "Orphan guard"})["thread_id"]

    cases: list[tuple[dict[str, Any], str]] = [
        ({"job_id": "job-missing", "verdict": "PASS", "thread_id": thread_id}, "job_not_found"),
        ({"job_id": running_job, "verdict": "PASS", "thread_id": thread_id}, "job_running"),
        ({"job_id": awaiting_job, "verdict": "PASS", "thread_id": "thr-missing"}, "thread_not_found"),
    ]
    for terminal_job in terminal_jobs:
        cases.append((
            {"job_id": terminal_job, "verdict": "PASS", "thread_id": thread_id},
            "job_terminal",
        ))

    for args, expected_code in cases:
        with pytest.raises(RelayError) as exc:
            _call(store, "relaypass_submit_review", args)
        assert exc.value.code == expected_code
        assert hub.list_external_reviews() == []
        assert store.load_job(awaiting_job)["state"] == "awaiting_review"
        assert hub.get_thread(thread_id, include_details=False)["state"] == "open"
        assert not (store.job_dir(awaiting_job) / "events.jsonl").exists()


def test_request_revision_builds_blocking_only_rework_prompt(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    job_id = _create_job(store, job_id="job-rev-1", state="awaiting_review")
    thread_id = _call(store, "relaypass_thread_create", {
        "title": "Revision",
        "job_id": job_id,
    })["thread_id"]

    result = _call(store, "relaypass_request_revision", {
        "job_id": job_id,
        "reviewer": "ext-reviewer",
        "summary": "Fix blocking defects",
        "findings": ["P1: missing null check", "P3: rename helper", "P2: timeout race"],
        "body": "",
        "thread_id": thread_id,
        "must_preserve": ["Keep public API stable", "Do not modify schema"],
        "review_id": "rev-fixed-1",
    })
    review = result["review"]
    assert result["job_id"] == job_id
    assert result["job_state"] == "changes_requested"
    assert result["blocking_count"] == 2
    assert review["review_id"] == "rev-fixed-1"
    assert review["verdict"] == "CHANGES_REQUESTED"
    assert review["reviewer"] == "ext-reviewer"
    assert review["blocking_findings"] == ["P1: missing null check", "P2: timeout race"]
    assert review["must_preserve"] == ["Keep public API stable", "Do not modify schema"]

    prompt = result["rework_prompt"]
    assert isinstance(prompt, str)
    assert "P1: missing null check" in prompt
    assert "P2: timeout race" in prompt
    assert "P3: rename helper" not in prompt
    assert "Keep public API stable" in prompt
    assert "Do not modify schema" in prompt
    assert "## Must-Preserve Invariants" in prompt

    assert hub.get_thread(thread_id, include_details=False)["state"] == "needs_revision"
    assert len(hub.list_external_reviews(job_id=job_id)) == 1
    assert store.load_job(job_id)["state"] == "changes_requested"


def test_submit_review_pass_allows_p3_advisory_and_sets_ready_state(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    job_id = _create_job(store, job_id="job-pass-1", state="awaiting_review")
    thread_id = _call(store, "relaypass_thread_create", {
        "title": "Pass",
        "job_id": job_id,
    })["thread_id"]

    result = _call(store, "relaypass_submit_review", {
        "job_id": job_id,
        "verdict": "pass",
        "summary": "Ship it",
        "findings": ["P3: optional cleanup"],
        "thread_id": thread_id,
    })
    assert result["review"]["verdict"] == "PASS"
    assert result["review"]["blocking_findings"] == []
    assert result["job_state"] == "ready_for_final_review"
    assert result["blocking_count"] == 0
    assert result["rework_prompt"] is None
    assert _hub(store).get_thread(thread_id, include_details=False)["state"] == "waiting_approval"


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------


def test_approve_direct_and_local_approval_requests(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    job_id = _create_job(store, job_id="job-approve-1", state="awaiting_review")
    thread_id = _call(store, "relaypass_thread_create", {
        "title": "Approve",
        "job_id": job_id,
    })["thread_id"]

    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_approve", {})
    assert exc.value.code == "invalid_args"

    direct = _call(store, "relaypass_approve", {
        "job_id": job_id,
        "thread_id": thread_id,
        "reviewer": "architect",
        "summary": "Looks good",
        "must_preserve": ["Keep public API stable"],
    })
    assert direct["status"] == "approved"
    assert direct["review"]["job_state"] == "ready_for_final_review"
    assert direct["review"]["review"]["verdict"] == "PASS"
    assert direct["thread"]["state"] == "approved"
    assert direct["thread"]["must_preserve"] == ["Keep public API stable"]
    assert store.load_job(job_id)["state"] == "ready_for_final_review"

    waiting = _call(store, "relaypass_approve", {
        "job_id": job_id,
        "thread_id": thread_id,
        "reviewer": "architect",
        "summary": "Needs local sign-off",
        "request_local_approval": True,
    })
    assert waiting["status"] == "waiting_approval"
    approval = waiting["approval"]
    assert approval["status"] == "pending"
    assert approval["action"] == "approve_job"
    assert approval["thread_id"] == thread_id
    assert approval["job_id"] == job_id
    assert waiting["handoff_prompt"] == (
        f"Review pending relaypass approval {approval['approval_id']} (thread {thread_id}) locally: "
        f"relaypass approve {approval['approval_id']}"
    )
    assert waiting["review"]["review"]["verdict"] == "PASS"
    assert hub.get_thread(thread_id, include_details=False)["state"] == "waiting_approval"

    fetched = _call(store, "relaypass_approvals", {"approval_id": approval["approval_id"]})
    assert fetched == {"approval": approval}
    listed = _call(store, "relaypass_approvals", {"thread_id": thread_id, "status": "pending"})
    assert listed["count"] == 1
    assert listed["approvals"][0]["approval_id"] == approval["approval_id"]

    decided = hub.decide_approval(
        approval["approval_id"], approve=True, decided_by="local_user", note="ok"
    )
    assert decided["status"] == "approved"
    assert hub.get_thread(thread_id, include_details=False)["state"] == "approved"
    assert _call(store, "relaypass_approvals", {"status": "pending"}) == {"approvals": [], "count": 0}


def test_approve_thread_only_paths(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    thread_id = _call(store, "relaypass_thread_create", {"title": "Thread only"})["thread_id"]

    ticket = _call(store, "relaypass_approve", {
        "thread_id": thread_id,
        "request_local_approval": True,
    })
    assert ticket["status"] == "waiting_approval"
    assert ticket["approval"]["action"] == "approve_thread"
    assert ticket["review"] is None
    assert hub.get_thread(thread_id, include_details=False)["state"] == "waiting_approval"

    direct = _call(store, "relaypass_approve", {
        "thread_id": thread_id,
        "must_preserve": ["Keep CLI stable"],
    })
    assert direct["status"] == "approved"
    assert direct["review"] is None
    assert direct["thread"]["state"] == "approved"
    assert direct["thread"]["must_preserve"] == ["Keep CLI stable"]


# ---------------------------------------------------------------------------
# Advisory file reservations
# ---------------------------------------------------------------------------


def test_reserve_files_conflict_release_and_validation(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    thread_a = _call(store, "relaypass_thread_create", {"title": "Agent A"})["thread_id"]
    thread_b = _call(store, "relaypass_thread_create", {"title": "Agent B"})["thread_id"]

    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_reserve_files", {"thread_id": thread_a})
    assert exc.value.code == "invalid_args"

    first = _call(store, "relaypass_reserve_files", {
        "thread_id": thread_a,
        "agent": "agent-a",
        "paths": ["src/app.py"],
        "reason": "edit",
    })
    assert first["agent"] == "agent-a"
    assert first["paths"] == ["src/app.py"]
    assert first["reason"] == "edit"
    assert first["conflicts"] == []
    assert first["released_at"] is None

    same_agent = _call(store, "relaypass_reserve_files", {
        "thread_id": thread_a,
        "agent": "agent-a",
        "paths": ["src/app.py"],
    })
    assert same_agent["conflicts"] == []

    conflict = _call(store, "relaypass_reserve_files", {
        "thread_id": thread_b,
        "agent": "agent-b",
        "paths": ["src"],
    })
    assert len(conflict["conflicts"]) == 2
    conflict_entries = {entry["reservation_id"]: entry for entry in conflict["conflicts"]}
    assert set(conflict_entries) == {first["reservation_id"], same_agent["reservation_id"]}
    for entry in conflict_entries.values():
        assert entry["agent"] == "agent-a"
        assert entry["thread_id"] == thread_a
        assert entry["paths"] == ["src"]

    released = _call(store, "relaypass_reserve_files", {
        "release_reservation_id": first["reservation_id"],
    })
    assert released["reservation_id"] == first["reservation_id"]
    assert released["released_at"] is not None
    released_second = _call(store, "relaypass_reserve_files", {
        "release_reservation_id": same_agent["reservation_id"],
    })
    assert released_second["released_at"] is not None
    assert hub.list_reservations(thread_id=thread_a, active_only=True) == []

    after_release = _call(store, "relaypass_reserve_files", {
        "thread_id": thread_b,
        "agent": "agent-b",
        "paths": ["src/app.py"],
    })
    assert after_release["conflicts"] == []


# ---------------------------------------------------------------------------
# Full two-client end-to-end collaboration loop
# ---------------------------------------------------------------------------


def test_two_client_end_to_end_collaboration_loop(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    local_store = JobStore(state_dir)
    remote_store = JobStore(state_dir)
    job_id = _create_job(local_store, job_id="job-e2e-1", state="created")
    _patch_path(local_store, job_id).write_text(
        "diff --git a/mod.py b/mod.py\n+api()\n",
        encoding="utf-8",
        newline="\n",
    )

    thread = _call(remote_store, "relaypass_thread_create", {
        "title": "E2E collaboration",
        "goal": "Ship safe change",
        "job_id": job_id,
        "created_by": "architect",
        "state": "planning",
    })
    thread_id = thread["thread_id"]

    decision = _call(remote_store, "relaypass_request_decision", {
        "thread_id": thread_id,
        "question": "Preserve legacy flags?",
        "options": ["Preserve", "Remove"],
        "requested_by": "implementer",
    })
    assert "diff --git a/mod.py b/mod.py" in decision["diff_excerpt"]
    assert job_id in decision["context_packet"]
    assert decision["handoff_prompt"]

    resolved = _call(remote_store, "relaypass_submit_decision", {
        "decision_id": decision["decision_id"],
        "decision": "Preserve",
        "decided_by": "architect",
        "rationale": "No breaking changes",
        "must_preserve": ["Keep public API stable"],
        "next_state": "planning",
    })
    assert resolved["must_preserve"] == ["Keep public API stable"]

    job = local_store.load_job(job_id)
    job.update(state="awaiting_review", rounds=[{"round_index": 1}], backend="fake")
    local_store.save_job(job)

    revision = _call(remote_store, "relaypass_request_revision", {
        "job_id": job_id,
        "reviewer": "external-reviewer",
        "summary": "Fix the blocking timeout bug",
        "findings": ["P1: timeout path leaks", "P3: tidy docstring"],
        "thread_id": thread_id,
        "must_preserve": ["Keep public API stable", "Do not modify schema"],
    })
    assert revision["job_state"] == "changes_requested"
    assert revision["blocking_count"] == 1
    prompt = revision["rework_prompt"]
    assert isinstance(prompt, str)
    assert "P1: timeout path leaks" in prompt
    assert "P3: tidy docstring" not in prompt
    assert "Keep public API stable" in prompt
    assert "Do not modify schema" in prompt

    job = local_store.load_job(job_id)
    job.update(state="awaiting_review", rounds=[{"round_index": 1}, {"round_index": 2}])
    local_store.save_job(job)

    passed = _call(remote_store, "relaypass_submit_review", {
        "job_id": job_id,
        "verdict": "PASS",
        "reviewer": "external-reviewer",
        "summary": "Blocking defect fixed",
        "findings": ["P3: optional rename"],
        "thread_id": thread_id,
    })
    assert passed["job_state"] == "ready_for_final_review"
    assert passed["blocking_count"] == 0
    assert passed["rework_prompt"] is None

    waiting = _call(remote_store, "relaypass_approve", {
        "job_id": job_id,
        "thread_id": thread_id,
        "reviewer": "architect",
        "summary": "Ready for local sign-off",
        "must_preserve": ["Keep public API stable"],
        "request_local_approval": True,
    })
    assert waiting["status"] == "waiting_approval"
    approval = waiting["approval"]
    assert approval["action"] == "approve_job"
    assert approval["status"] == "pending"
    assert waiting["review"]["review"]["verdict"] == "PASS"
    assert approval["approval_id"] in waiting["handoff_prompt"]

    pending = _call(local_store, "relaypass_approvals", {
        "thread_id": thread_id,
        "status": "pending",
    })
    assert pending["count"] == 1
    assert pending["approvals"][0]["approval_id"] == approval["approval_id"]
    fetched = _call(local_store, "relaypass_approvals", {"approval_id": approval["approval_id"]})
    assert fetched["approval"]["status"] == "pending"

    decided = HubStore(state_dir).decide_approval(
        approval["approval_id"], approve=True, decided_by="local_user", note="Approved locally"
    )
    assert decided["status"] == "approved"

    final_thread = _call(local_store, "relaypass_thread_get", {"thread_id": thread_id})
    assert final_thread["state"] == "approved"
    assert final_thread["exec_state"] == "ready_for_final_review"
    assert final_thread["must_preserve"] == ["Keep public API stable", "Do not modify schema"]

    final_job = local_store.load_job(job_id)
    assert final_job["state"] == "ready_for_final_review"
    assert final_job["last_review"]["verdict"] == "PASS"

    reviews = HubStore(state_dir).list_external_reviews(job_id=job_id)
    verdicts = [review["verdict"] for review in reviews]
    assert verdicts.count("CHANGES_REQUESTED") == 1
    assert verdicts.count("PASS") == 2
