"""Regression tests for Hub CLI commands, local approvals, and workbench snapshot building."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from relaypass import hub_cli
from relaypass.core import RelayError, utc_now
from relaypass.hub_cli import add_hub_subparsers, build_workbench_snapshot, run_hub_command
from relaypass.hub_store import HubStore
from relaypass.store import JobStore


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="relaypass-test")
    sub = parser.add_subparsers(dest="cmd", required=True)
    add_hub_subparsers(sub)
    return parser


def _env(tmp_path: Path) -> tuple[JobStore, HubStore]:
    state_dir = tmp_path / "state"
    return JobStore(state_dir), HubStore(state_dir)


def _create_job(store: JobStore, job_id: str, *, state: str = "completed", **extra: Any) -> dict[str, Any]:
    job: dict[str, Any] = {
        "job_id": job_id,
        "state": state,
        "backend": "fake",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "rounds": [],
    }
    job.update(extra)
    store.create_job(job)
    return job


def _seed_approval(
    hub: HubStore,
    *,
    thread_id: str = "thr-1",
    job_id: str | None = None,
    approval_id: str = "apr-1",
    action: str = "Apply patch",
) -> dict[str, Any]:
    hub.create_thread(title="Approval thread", job_id=job_id, thread_id=thread_id)
    return hub.request_approval(
        action=action, summary="Bounded change", thread_id=thread_id, job_id=job_id, approval_id=approval_id
    )


def test_add_hub_subparsers_parses_all_commands(tmp_path: Path) -> None:
    parser = _parser()

    approve = parser.parse_args(["approve", "apr-1"])
    assert approve.cmd == "approve"
    assert approve.approval_id == "apr-1"
    assert approve.by == "local_user"
    assert approve.note == ""

    approve_opts = parser.parse_args(["approve", "apr-2", "--by", "alice", "--note", "looks good"])
    assert (approve_opts.approval_id, approve_opts.by, approve_opts.note) == ("apr-2", "alice", "looks good")

    reject = parser.parse_args(["reject", "apr-3"])
    assert reject.cmd == "reject"
    assert reject.approval_id == "apr-3"
    assert reject.by == "local_user"
    assert reject.reason == ""

    reject_opts = parser.parse_args(["reject", "apr-4", "--by", "bob", "--reason", "needs tests"])
    assert (reject_opts.approval_id, reject_opts.by, reject_opts.reason) == ("apr-4", "bob", "needs tests")

    status = parser.parse_args(["hub", "status"])
    assert (status.cmd, status.hub_cmd) == ("hub", "status")

    threads = parser.parse_args(["hub", "threads", "--state", "planning", "--job-id", "job-1", "--limit", "5"])
    assert (threads.state, threads.job_id, threads.limit) == ("planning", "job-1", 5)

    approvals = parser.parse_args(
        ["hub", "approvals", "--status", "pending", "--thread-id", "thr-1", "--job-id", "job-1", "--limit", "7"]
    )
    assert (approvals.status, approvals.thread_id, approvals.job_id, approvals.limit) == ("pending", "thr-1", "job-1", 7)

    decisions = parser.parse_args(
        ["hub", "decisions", "--status", "resolved", "--thread-id", "thr-1", "--limit", "8"]
    )
    assert (decisions.status, decisions.thread_id, decisions.limit) == ("resolved", "thr-1", 8)

    output = tmp_path / "workbench.html"
    snapshot = parser.parse_args(
        [
            "hub",
            "snapshot",
            "--format",
            "html",
            "--output",
            str(output),
            "--raw",
            "--limit",
            "12",
            "--max-diff-chars",
            "345",
        ]
    )
    assert (snapshot.cmd, snapshot.hub_cmd) == ("hub", "snapshot")
    assert snapshot.format == "html"
    assert snapshot.output == output
    assert snapshot.raw is True
    assert snapshot.limit == 12
    assert snapshot.max_diff_chars == 345


def test_add_hub_subparsers_parses_decision_cancel() -> None:
    parser = _parser()
    default = parser.parse_args(["hub", "decision-cancel", "dec-1"])
    assert (default.cmd, default.hub_cmd) == ("hub", "decision-cancel")
    assert (default.decision_id, default.by, default.reason, default.next_state) == (
        "dec-1", "local_user", "", "planning"
    )
    opts = parser.parse_args(
        [
            "hub", "decision-cancel", "dec-2",
            "--by", "reviewer", "--reason", "obsolete", "--next-state", "needs_revision",
        ]
    )
    assert (opts.decision_id, opts.by, opts.reason, opts.next_state) == (
        "dec-2", "reviewer", "obsolete", "needs_revision"
    )
    with pytest.raises(SystemExit):
        parser.parse_args(["hub", "decision-cancel", "dec-3", "--next-state", "bogus"])


def test_hub_decision_cancel_end_to_end(tmp_path: Path) -> None:
    store, hub = _env(tmp_path)
    parser = _parser()
    hub.create_thread(title="Decision thread", thread_id="thr-dec")
    hub.request_decision("thr-dec", question="First?", requested_by="arch", decision_id="dec-1")
    hub.request_decision("thr-dec", question="Second?", requested_by="arch", decision_id="dec-2")

    code, payload = run_hub_command(
        parser.parse_args(
            [
                "hub", "decision-cancel", "dec-1",
                "--by", "reviewer", "--reason", "outdated", "--next-state", "needs_revision",
            ]
        ),
        store,
    )
    assert code == 0
    assert isinstance(payload, dict)
    assert payload["ok"] is True
    cancelled = payload["decision"]
    assert cancelled["decision_id"] == "dec-1"
    assert cancelled["status"] == "cancelled"
    assert cancelled["decided_by"] == "reviewer"
    assert cancelled["rationale"] == "outdated"
    assert cancelled["thread_state"] == "waiting_decision"
    assert cancelled["remaining_pending_decisions"] == 1
    assert hub.get_thread("thr-dec")["state"] == "waiting_decision"

    code, payload = run_hub_command(
        parser.parse_args(["hub", "decision-cancel", "dec-2", "--next-state", "needs_revision"]), store
    )
    assert code == 0
    assert isinstance(payload, dict)
    cancelled = payload["decision"]
    assert cancelled["decided_by"] == "local_user"
    assert cancelled["rationale"] == ""
    assert cancelled["thread_state"] == "needs_revision"
    assert cancelled["remaining_pending_decisions"] == 0
    assert hub.get_thread("thr-dec")["state"] == "needs_revision"

    with pytest.raises(RelayError) as not_pending:
        run_hub_command(parser.parse_args(["hub", "decision-cancel", "dec-2"]), store)
    assert not_pending.value.code == "decision_not_pending"
    with pytest.raises(RelayError) as not_found:
        run_hub_command(parser.parse_args(["hub", "decision-cancel", "dec-missing"]), store)
    assert not_found.value.code == "decision_not_found"


def test_approve_and_reject_resolve_tickets_and_update_thread_state(tmp_path: Path) -> None:
    store, hub = _env(tmp_path)
    parser = _parser()
    _seed_approval(hub, thread_id="thr-approve", job_id="job-1", approval_id="apr-approve")
    _seed_approval(hub, thread_id="thr-reject", job_id="job-2", approval_id="apr-reject")
    assert hub.get_thread("thr-approve")["state"] == "waiting_approval"
    assert hub.get_thread("thr-reject")["state"] == "waiting_approval"

    approve_args = parser.parse_args(["approve", "apr-approve", "--by", "reviewer", "--note", "ship it"])
    code, payload = run_hub_command(approve_args, store)
    assert code == 0
    assert isinstance(payload, dict)
    assert payload["ok"] is True
    approval = payload["approval"]
    assert approval["status"] == "approved"
    assert approval["decided_by"] == "reviewer"
    assert approval["decision_note"] == "ship it"
    assert approval["decided_at"]
    assert hub.get_thread("thr-approve")["state"] == "approved"

    reject_args = parser.parse_args(["reject", "apr-reject", "--reason", "add regression tests"])
    code, payload = run_hub_command(reject_args, store)
    assert code == 0
    assert isinstance(payload, dict)
    assert payload["approval"]["status"] == "rejected"
    assert payload["approval"]["decided_by"] == "local_user"
    assert payload["approval"]["decision_note"] == "add regression tests"
    assert hub.get_thread("thr-reject")["state"] == "needs_revision"

    with pytest.raises(RelayError) as not_pending:
        run_hub_command(approve_args, store)
    assert not_pending.value.code == "approval_not_pending"

    with pytest.raises(RelayError) as not_pending_reject:
        run_hub_command(reject_args, store)
    assert not_pending_reject.value.code == "approval_not_pending"

    missing = parser.parse_args(["approve", "apr-missing"])
    with pytest.raises(RelayError) as not_found:
        run_hub_command(missing, store)
    assert not_found.value.code == "approval_not_found"


def test_hub_status_threads_approvals_and_decisions(tmp_path: Path) -> None:
    store, hub = _env(tmp_path)
    parser = _parser()
    _create_job(store, "job-done", state="completed")
    _create_job(store, "job-run", state="running")
    hub.create_thread(title="Done thread", thread_id="thr-done", job_id="job-done")
    hub.create_thread(title="Unlinked thread", thread_id="thr-none")
    hub.create_thread(title="Approval thread", thread_id="thr-run", job_id="job-run")
    hub.request_decision(
        "thr-done", question="Ship canary?", requested_by="local", job_id="job-done", decision_id="dec-1"
    )
    hub.request_approval(
        action="Apply patch", summary="Bounded", thread_id="thr-run", job_id="job-run", approval_id="apr-1"
    )

    code, status = run_hub_command(parser.parse_args(["hub", "status"]), store)
    assert code == 0
    assert isinstance(status, dict)
    assert status["ok"] is True
    assert status["threads_total"] == 3
    assert status["pending_decisions"] == 1
    assert status["pending_approvals"] == 1
    assert status["external_reviews"] == 0

    code, threads = run_hub_command(parser.parse_args(["hub", "threads"]), store)
    assert code == 0
    assert isinstance(threads, dict)
    assert threads["ok"] is True
    assert threads["count"] == 3
    by_id = {item["thread_id"]: item for item in threads["threads"]}
    assert by_id["thr-done"]["exec_state"] == "completed"
    assert by_id["thr-run"]["exec_state"] == "running"
    assert by_id["thr-none"]["exec_state"] is None

    code, filtered = run_hub_command(
        parser.parse_args(["hub", "threads", "--state", "waiting_approval", "--job-id", "job-run", "--limit", "5"]),
        store,
    )
    assert code == 0
    assert isinstance(filtered, dict)
    assert filtered["count"] == 1
    assert filtered["threads"][0]["thread_id"] == "thr-run"

    code, approvals = run_hub_command(
        parser.parse_args(
            ["hub", "approvals", "--status", "pending", "--thread-id", "thr-run", "--job-id", "job-run", "--limit", "5"]
        ),
        store,
    )
    assert code == 0
    assert isinstance(approvals, dict)
    assert approvals["count"] == 1
    assert approvals["approvals"][0]["approval_id"] == "apr-1"

    code, empty_approvals = run_hub_command(
        parser.parse_args(["hub", "approvals", "--status", "approved", "--thread-id", "thr-run"]), store
    )
    assert code == 0
    assert isinstance(empty_approvals, dict)
    assert empty_approvals["approvals"] == []
    assert empty_approvals["count"] == 0

    code, decisions = run_hub_command(
        parser.parse_args(["hub", "decisions", "--status", "pending", "--thread-id", "thr-done", "--limit", "5"]),
        store,
    )
    assert code == 0
    assert isinstance(decisions, dict)
    assert decisions["count"] == 1
    assert decisions["decisions"][0]["decision_id"] == "dec-1"


def test_build_workbench_snapshot_joins_hub_and_jobs(tmp_path: Path) -> None:
    store, hub = _env(tmp_path)
    patch_text = "diff --git a/mod.py b/mod.py\n+added line\n" * 4
    _create_job(
        store,
        "job-1",
        state="completed",
        backend="fake",
        rounds=[{"round_index": 1}, {"round_index": 2}],
        last_verify={"passed": True},
        updated_at="2026-01-02T03:00:00+00:00",
    )
    patch = store.job_dir("job-1") / "changes.patch"
    patch.parent.mkdir(parents=True, exist_ok=True)
    patch.write_text(patch_text, encoding="utf-8")

    _create_job(
        store,
        "job-2",
        state="gate_failed",
        rounds=[{"round_index": 1}],
        error="out of scope paths",
        updated_at="2026-01-02T02:00:00+00:00",
    )
    _create_job(
        store,
        "job-3",
        state="ready_for_final_review",
        last_verify={"passed": False},
        updated_at="2026-01-02T01:00:00+00:00",
    )

    hub.create_thread(
        title="Ship feature",
        goal="Land safely",
        cwd="/repo",
        job_id="job-1",
        must_preserve=["public API"],
        thread_id="thr-1",
    )
    hub.post_message("thr-1", sender="planner", role="architect", body="context")
    hub.request_decision(
        "thr-1",
        question="Choose rollout?",
        requested_by="local",
        options=["Canary", "Full"],
        context_packet="packet",
        diff_excerpt="+added line",
        job_id="job-1",
        decision_id="dec-1",
    )
    hub.request_approval(
        action="Apply patch",
        summary="Touches one module",
        thread_id="thr-1",
        job_id="job-1",
        approval_id="apr-1",
    )
    hub.record_external_review(
        job_id="job-1",
        thread_id="thr-1",
        verdict="PASS",
        reviewer="external-review",
        summary="Looks safe",
        findings=["P3: naming nit"],
        blocking_findings=[],
    )

    snapshot = build_workbench_snapshot(store, hub, limit=10, max_diff_chars=12)
    assert snapshot["schema_version"] == "1.9-readonly-v1"
    assert snapshot["summary"]["pending_decisions"] == 1
    assert snapshot["summary"]["pending_approvals"] == 1
    assert snapshot["summary"]["external_reviews"] == 1
    assert snapshot["summary"]["threads_total"] == 1
    assert snapshot["summary"]["jobs_total"] == 3
    assert snapshot["summary"]["active_reservations"] == 0

    thread = snapshot["threads"][0]
    assert thread["thread_id"] == "thr-1"
    assert thread["collab_state"] == "waiting_approval"
    assert thread["exec_state"] == "completed"
    assert thread["messages_count"] == 1
    assert thread["must_preserve"] == ["public API"]

    decision = snapshot["pending_decisions"][0]
    assert decision["decision_id"] == "dec-1"
    assert decision["question"] == "Choose rollout?"
    assert decision["options"] == ["Canary", "Full"]
    assert decision["status"] == "pending"

    approval = snapshot["pending_approvals"][0]
    assert approval["approval_id"] == "apr-1"
    assert approval["action"] == "Apply patch"
    assert approval["status"] == "pending"

    review = snapshot["external_reviews"][0]
    assert review["review_id"]
    assert review["verdict"] == "PASS"
    assert review["blocking_findings"] == []
    assert review["findings"] == ["P3: naming nit"]

    jobs_by_id = {job["job_id"]: job for job in snapshot["jobs"]}
    job_one = jobs_by_id["job-1"]
    assert job_one["rounds_count"] == 2
    assert job_one["gate_passed"] is True
    assert job_one["diff_excerpt"] == patch_text[:12]
    job_two = jobs_by_id["job-2"]
    assert job_two["state"] == "gate_failed"
    assert job_two["gate_passed"] is False
    assert job_two["gate_details"] == "out of scope paths"
    assert jobs_by_id["job-3"]["gate_passed"] is False

    untruncated = build_workbench_snapshot(store, hub, limit=10, max_diff_chars=1000)
    assert {job["job_id"]: job for job in untruncated["jobs"]}["job-1"]["diff_excerpt"] == patch_text
    zero_diff = build_workbench_snapshot(store, hub, limit=10, max_diff_chars=0)
    assert {job["job_id"]: job for job in zero_diff["jobs"]}["job-1"]["diff_excerpt"] == ""

    with pytest.raises(RelayError) as bad_limit:
        build_workbench_snapshot(store, hub, limit=0)
    assert bad_limit.value.code == "invalid_args"
    with pytest.raises(RelayError) as bad_chars:
        build_workbench_snapshot(store, hub, max_diff_chars=-1)
    assert bad_chars.value.code == "invalid_args"


def test_build_workbench_snapshot_skips_linked_patch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, hub = _env(tmp_path)
    _create_job(store, "job-link", state="completed")
    target = tmp_path / "outside.patch"
    target.write_text("SECRET_PATCH_CONTENT\n", encoding="utf-8")
    patch = store.job_dir("job-link") / "changes.patch"
    patch.parent.mkdir(parents=True, exist_ok=True)
    try:
        patch.symlink_to(target)
    except (OSError, NotImplementedError):
        monkeypatch.setattr(hub_cli, "_is_link_or_junction", lambda path: Path(path) == patch)

    snapshot = build_workbench_snapshot(store, hub)
    job = snapshot["jobs"][0]
    assert job["job_id"] == "job-link"
    assert job["diff_excerpt"] == ""
    assert "SECRET_PATCH_CONTENT" not in json.dumps(snapshot)


def _seed_workbench_state(tmp_path: Path) -> tuple[JobStore, HubStore]:
    store, hub = _env(tmp_path)
    _create_job(
        store,
        "job-1",
        state="completed",
        backend="fake",
        rounds=[{"round_index": 1}],
        last_verify={"passed": True},
    )
    patch = store.job_dir("job-1") / "changes.patch"
    patch.parent.mkdir(parents=True, exist_ok=True)
    patch.write_text("diff --git a/a.py b/a.py\n+added\n", encoding="utf-8")

    hub.create_thread(title="Release readiness", goal="Ship safely", job_id="job-1", thread_id="thr-1")
    hub.post_message("thr-1", sender="planner", role="architect", body="hello")
    hub.request_decision(
        "thr-1", question="Ship canary?", requested_by="local", job_id="job-1", decision_id="dec-1"
    )
    hub.request_approval(
        action="Apply patch to main",
        summary="Bounded change",
        thread_id="thr-1",
        job_id="job-1",
        approval_id="apr-1",
    )
    hub.record_external_review(
        job_id="job-1",
        thread_id="thr-1",
        verdict="PASS",
        reviewer="external-reviewer",
        summary="Looks good",
        findings=[],
        blocking_findings=[],
    )
    return store, hub


def test_hub_snapshot_html_output_raw_and_json(tmp_path: Path) -> None:
    store, _hub = _seed_workbench_state(tmp_path)
    parser = _parser()
    out = tmp_path / "reports" / "workbench.html"

    code, payload = run_hub_command(
        parser.parse_args(
            ["hub", "snapshot", "--format", "html", "--output", str(out), "--limit", "10", "--max-diff-chars", "500"]
        ),
        store,
    )
    assert code == 0
    assert isinstance(payload, dict)
    assert payload["ok"] is True
    assert payload["format"] == "html"
    assert payload["output"] == str(out.resolve())
    assert payload["summary"]["pending_approvals"] == 1

    html_text = out.read_text(encoding="utf-8")
    assert payload["bytes"] == len(html_text.encode("utf-8"))
    assert html_text.startswith("<!DOCTYPE html>")
    assert "<style>" in html_text and "<script>" in html_text
    assert "http://" not in html_text and "https://" not in html_text
    assert "Release readiness" in html_text
    assert "waiting_approval" in html_text
    assert "completed" in html_text
    assert "Ship canary?" in html_text
    assert "Apply patch to main" in html_text
    assert "Pending Decisions" in html_text and "Pending Approvals" in html_text
    assert "Looks good" in html_text
    assert [item.name for item in out.parent.iterdir()] == ["workbench.html"]

    code, raw = run_hub_command(parser.parse_args(["hub", "snapshot", "--format", "html", "--raw"]), store)
    assert code == 0
    assert isinstance(raw, str)
    assert raw.startswith("<!DOCTYPE html>")
    assert "Ship canary?" in raw and "waiting_approval" in raw and "completed" in raw

    code, envelope = run_hub_command(parser.parse_args(["hub", "snapshot", "--format", "html"]), store)
    assert code == 0
    assert isinstance(envelope, dict)
    assert envelope["ok"] is True
    assert envelope["format"] == "html"
    assert envelope["html"].startswith("<!DOCTYPE html>")
    assert envelope["summary"]["pending_decisions"] == 1

    code, snapshot_payload = run_hub_command(parser.parse_args(["hub", "snapshot", "--limit", "10"]), store)
    assert code == 0
    assert isinstance(snapshot_payload, dict)
    assert snapshot_payload["ok"] is True
    assert snapshot_payload["schema_version"] == "1.9-readonly-v1"
    assert snapshot_payload["summary"]["pending_approvals"] == 1

    json_out = tmp_path / "reports" / "snapshot.json"
    code, json_result = run_hub_command(
        parser.parse_args(["hub", "snapshot", "--output", str(json_out)]), store
    )
    assert code == 0
    assert isinstance(json_result, dict)
    assert json_result["format"] == "json"
    written = json.loads(json_out.read_text(encoding="utf-8"))
    assert written["schema_version"] == "1.9-readonly-v1"

    with pytest.raises(RelayError) as bad_limit:
        run_hub_command(parser.parse_args(["hub", "snapshot", "--limit", "0"]), store)
    assert bad_limit.value.code == "invalid_args"


def test_hub_snapshot_output_rejects_symlink_target_and_linked_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _hub = _seed_workbench_state(tmp_path)
    parser = _parser()
    victim = tmp_path / "victim.html"
    victim.write_text("KEEP_ME", encoding="utf-8")
    link = tmp_path / "linked-output.html"
    try:
        link.symlink_to(victim)
    except (OSError, NotImplementedError):
        monkeypatch.setattr(hub_cli, "_is_link_or_junction", lambda path: Path(path) == link)

    args = parser.parse_args(["hub", "snapshot", "--format", "html", "--output", str(link)])
    with pytest.raises(RelayError) as linked_target:
        run_hub_command(args, store)
    assert linked_target.value.code == "invalid_args"
    assert victim.read_text(encoding="utf-8") == "KEEP_ME"

    linked_dir = tmp_path / "linked-dir"
    monkeypatch.setattr(hub_cli, "_is_link_or_junction", lambda path: Path(path) == linked_dir)
    nested = linked_dir / "nested" / "workbench.html"
    args = parser.parse_args(["hub", "snapshot", "--format", "html", "--output", str(nested)])
    with pytest.raises(RelayError) as linked_ancestor:
        run_hub_command(args, store)
    assert linked_ancestor.value.code == "invalid_args"
    assert not nested.exists()
