"""Tests for Collaboration Hub & External Reviewer MCP tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from relaypass.core import RelayError
from relaypass.hub_store import (
    HubStore,
)
from relaypass.store import JobStore
from hub_mcp_helpers import _call, _create_job, _hub, _job_store, _patch_path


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


def test_submit_review_rejects_thread_bound_to_another_job_without_mutation(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    job_a = _create_job(store, job_id="job-bound-a", state="awaiting_review")
    job_b = _create_job(store, job_id="job-bound-b", state="awaiting_review")
    thread_b = _call(store, "relaypass_thread_create", {
        "title": "Bound B",
        "job_id": job_b,
        "must_preserve": ["keep B invariant"],
    })["thread_id"]
    thread_before = hub.get_thread(thread_b, include_details=False)

    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_submit_review", {
            "job_id": job_a,
            "verdict": "PASS",
            "reviewer": "external",
            "summary": "Looks good",
            "thread_id": thread_b,
        })

    assert exc.value.code == "invalid_args"
    assert "belongs to another job" in exc.value.message
    assert hub.get_thread(thread_b, include_details=False) == thread_before
    assert hub.list_external_reviews() == []
    job_a_data = store.load_job(job_a)
    assert job_a_data["state"] == "awaiting_review"
    assert not job_a_data.get("external_reviews")


def test_submit_review_allows_unbound_and_matching_threads(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    job_a = _create_job(store, job_id="job-free-a", state="awaiting_review")
    job_b = _create_job(store, job_id="job-match-b", state="awaiting_review")
    unbound = _call(store, "relaypass_thread_create", {"title": "Unbound"})["thread_id"]
    matching = _call(store, "relaypass_thread_create", {
        "title": "Matching",
        "job_id": job_b,
    })["thread_id"]

    first = _call(store, "relaypass_submit_review", {
        "job_id": job_a,
        "verdict": "PASS",
        "summary": "Unbound thread works",
        "thread_id": unbound,
    })
    second = _call(store, "relaypass_submit_review", {
        "job_id": job_b,
        "verdict": "PASS",
        "summary": "Matching thread works",
        "thread_id": matching,
    })

    assert first["job_state"] == "ready_for_final_review"
    assert second["job_state"] == "ready_for_final_review"
    assert len(_hub(store).list_external_reviews(job_id=job_a)) == 1
    assert len(_hub(store).list_external_reviews(job_id=job_b)) == 1


def test_submit_review_retry_after_job_save_failure_reconciles_same_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    job_id = _create_job(store, job_id="job-idem-save", state="awaiting_review", rounds=[])
    original_save = store.save_job
    failures = {"left": 1}

    def flaky_save(job):
        if failures["left"]:
            failures["left"] -= 1
            raise OSError("injected job save failure")
        original_save(job)

    monkeypatch.setattr(store, "save_job", flaky_save)
    args = {
        "job_id": job_id,
        "verdict": "PASS",
        "reviewer": "external",
        "summary": "Looks good",
        "review_id": "rev-idem-1",
    }
    with pytest.raises(OSError):
        _call(store, "relaypass_submit_review", args)
    assert len(hub.list_external_reviews(job_id=job_id)) == 1
    assert not store.load_job(job_id).get("external_reviews")

    result = _call(store, "relaypass_submit_review", args)

    reviews = hub.list_external_reviews(job_id=job_id)
    assert len(reviews) == 1
    assert reviews[0]["review_id"] == "rev-idem-1"
    assert result["review"]["review_id"] == "rev-idem-1"
    job = store.load_job(job_id)
    assert len(job["external_reviews"]) == 1
    assert job["external_reviews"][0]["review_id"] == "rev-idem-1"
    assert job["state"] == "ready_for_final_review"


def test_submit_review_id_reuse_with_different_payload_fails_closed(tmp_path: Path) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    job_a = _create_job(store, job_id="job-dup-a", state="awaiting_review")
    job_b = _create_job(store, job_id="job-dup-b", state="awaiting_review")
    first = _call(store, "relaypass_submit_review", {
        "job_id": job_a,
        "verdict": "PASS",
        "reviewer": "external",
        "summary": "Original",
        "review_id": "rev-dup-1",
    })
    assert first["review"]["review_id"] == "rev-dup-1"

    for job_id, summary in ((job_a, "Different summary"), (job_b, "Original")):
        with pytest.raises(RelayError) as exc:
            _call(store, "relaypass_submit_review", {
                "job_id": job_id,
                "verdict": "PASS",
                "reviewer": "external",
                "summary": summary,
                "review_id": "rev-dup-1",
            })
        assert exc.value.code == "review_exists"
    assert len(hub.list_external_reviews()) == 1


def test_submit_review_retry_without_review_id_reconciles_unsynced_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    job_id = _create_job(store, job_id="job-idem-default", state="awaiting_review", rounds=[])
    original_save = store.save_job
    failures = {"left": 1}

    def flaky_save(job):
        if failures["left"]:
            failures["left"] -= 1
            raise OSError("injected job save failure")
        original_save(job)

    monkeypatch.setattr(store, "save_job", flaky_save)
    args = {
        "job_id": job_id,
        "verdict": "PASS",
        "reviewer": "external",
        "summary": "Looks good",
    }
    with pytest.raises(OSError):
        _call(store, "relaypass_submit_review", args)
    committed = hub.list_external_reviews(job_id=job_id)
    assert len(committed) == 1
    review_id = committed[0]["review_id"]
    assert review_id.startswith("rev-")
    assert not store.load_job(job_id).get("external_reviews")

    result = _call(store, "relaypass_submit_review", args)

    reviews = hub.list_external_reviews(job_id=job_id)
    assert len(reviews) == 1
    assert reviews[0]["review_id"] == review_id
    assert result["review"]["review_id"] == review_id
    job = store.load_job(job_id)
    assert len(job["external_reviews"]) == 1
    assert job["external_reviews"][0]["review_id"] == review_id
    assert job["state"] == "ready_for_final_review"

    follow_up = _call(store, "relaypass_submit_review", {
        "job_id": job_id,
        "verdict": "PASS",
        "reviewer": "external",
        "summary": "Second look",
    })
    assert follow_up["review"]["review_id"] != review_id
    assert len(hub.list_external_reviews(job_id=job_id)) == 2


@pytest.mark.parametrize("with_thread", [False, True])
def test_submit_review_id_reuse_with_different_must_preserve_fails_closed(
    tmp_path: Path, with_thread: bool
) -> None:
    store = _job_store(tmp_path)
    hub = _hub(store)
    job_id = _create_job(store, job_id="job-preserve-dup", state="awaiting_review")
    args: dict[str, Any] = {
        "job_id": job_id,
        "verdict": "PASS",
        "reviewer": "external",
        "summary": "Original",
        "must_preserve": ["A"],
        "review_id": "rev-preserve-1",
    }
    thread_id: str | None = None
    if with_thread:
        thread_id = _call(store, "relaypass_thread_create", {
            "title": "Preserve",
            "job_id": job_id,
        })["thread_id"]
        args["thread_id"] = thread_id
    first = _call(store, "relaypass_submit_review", args)
    assert first["review"]["must_preserve"] == ["A"]

    with pytest.raises(RelayError) as exc:
        _call(store, "relaypass_submit_review", {**args, "must_preserve": ["B"]})
    assert exc.value.code == "review_exists"
    reviews = hub.list_external_reviews(job_id=job_id)
    assert len(reviews) == 1
    assert reviews[0]["must_preserve"] == ["A"]
    job = store.load_job(job_id)
    assert job["external_reviews"][0]["must_preserve"] == ["A"]
    if thread_id is not None:
        thread = hub.get_thread(thread_id, include_details=False)
        assert thread["must_preserve"] == ["A"]
