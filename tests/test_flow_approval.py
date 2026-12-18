"""Offline tests for declarative flow approval gates and checkpoint resume."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from relaypass.core import RelayError
from relaypass.events import load_flow_checkpoint
from relaypass.flow import agent, flow
from relaypass.flow_approval import FlowApprovalPaused
from relaypass.flow_spec import parse_flow_spec, run_flow_spec
from relaypass.hub_store import HubStore
from relaypass.schemas import build_flow_schema, validate_against_schema
from relaypass.store import JobStore


def _flow_data(flow_id: str) -> dict[str, Any]:
    return {
        "flow": {"id": flow_id, "quiet": True},
        "agents": {"worker": {"backend": "fake", "allow_non_git": True}},
        "steps": [
            {"id": "step1", "kind": "run", "agent": "worker", "prompt": "Step 1"},
            {
                "id": "step2",
                "kind": "run",
                "agent": "worker",
                "depends_on": ["step1"],
                "prompt": "Step 2",
                "require_approval": True,
                "approval_summary": "Ship step 2",
            },
        ],
    }


def _pause(spec: Any, cwd: Path, state: Path) -> FlowApprovalPaused:
    with pytest.raises(FlowApprovalPaused) as exc_info:
        run_flow_spec(spec, cwd=cwd, state_dir=state)
    return exc_info.value


def test_require_approval_pauses_before_step_two(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYPASS_FAKE_SCRIPT", raising=False)
    state = tmp_path / "state"
    spec = parse_flow_spec(_flow_data("approval-pause"))

    paused = _pause(spec, tmp_path, state)

    assert paused.code == "flow_waiting_approval"
    assert paused.approval_id
    assert paused.step_id == "step2"
    assert paused.flow_id == "approval-pause"
    assert paused.status == "waiting_approval"
    assert paused.details["approval_id"] == paused.approval_id
    checkpoint = load_flow_checkpoint(state, "approval-pause")
    assert checkpoint["status"] == "waiting_approval"
    assert checkpoint["pending_approvals"] == {"step2": paused.approval_id}
    assert set(checkpoint["completed_stages"]) == {"step1"}
    assert len(JobStore(state).list_jobs()) == 1
    hub = HubStore(state)
    pending = hub.list_approvals(status="pending")
    assert len(pending) == 1
    assert pending[0]["approval_id"] == paused.approval_id
    assert pending[0]["action"] == "flow_step"
    assert pending[0]["summary"] == "Ship step 2"
    assert pending[0]["requested_by"] == "flow:approval-pause"
    assert pending[0]["payload"] == {"flow_id": "approval-pause", "step_id": "step2"}


def test_resume_while_pending_reuses_same_ticket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYPASS_FAKE_SCRIPT", raising=False)
    state = tmp_path / "state"
    spec = parse_flow_spec(_flow_data("approval-pending"))
    first = _pause(spec, tmp_path, state)

    with pytest.raises(FlowApprovalPaused) as exc_info:
        run_flow_spec(spec, cwd=tmp_path, state_dir=state, resume_from="approval-pending")

    assert exc_info.value.approval_id == first.approval_id
    hub = HubStore(state)
    assert len(hub.list_approvals()) == 1
    assert len(JobStore(state).list_jobs()) == 1
    checkpoint = load_flow_checkpoint(state, "approval-pending")
    assert checkpoint["pending_approvals"] == {"step2": first.approval_id}
    assert set(checkpoint["completed_stages"]) == {"step1"}


def test_approved_resume_skips_step_one_and_completes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYPASS_FAKE_SCRIPT", raising=False)
    state = tmp_path / "state"
    spec = parse_flow_spec(_flow_data("approval-approved"))
    paused = _pause(spec, tmp_path, state)
    first_checkpoint = load_flow_checkpoint(state, "approval-approved")
    step_one_job = first_checkpoint["completed_stages"]["step1"]["job_id"]
    hub = HubStore(state)
    hub.decide_approval(paused.approval_id, approve=True)

    result = run_flow_spec(spec, cwd=tmp_path, state_dir=state, resume_from="approval-approved")

    assert result["ok"] is True
    assert result["completed_steps"] == ["step1", "step2"]
    assert result["steps"]["step1"]["job_id"] == step_one_job
    assert len(JobStore(state).list_jobs()) == 2
    assert len(hub.list_approvals()) == 1
    assert hub.get_approval(paused.approval_id)["status"] == "approved"
    checkpoint = load_flow_checkpoint(state, "approval-approved")
    assert checkpoint["status"] == "completed"
    assert checkpoint["pending_approvals"] == {}
    assert set(checkpoint["completed_stages"]) == {"step1", "step2"}


def test_rejected_resume_fails_without_executing_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYPASS_FAKE_SCRIPT", raising=False)
    state = tmp_path / "state"
    spec = parse_flow_spec(_flow_data("approval-rejected"))
    paused = _pause(spec, tmp_path, state)
    hub = HubStore(state)
    hub.decide_approval(paused.approval_id, approve=False)

    with pytest.raises(RelayError) as exc_info:
        run_flow_spec(spec, cwd=tmp_path, state_dir=state, resume_from="approval-rejected")

    assert exc_info.value.code == "approval_rejected"
    assert exc_info.value.details["approval_id"] == paused.approval_id
    assert exc_info.value.details["step_id"] == "step2"
    assert len(JobStore(state).list_jobs()) == 1
    checkpoint = load_flow_checkpoint(state, "approval-rejected")
    assert checkpoint["status"] == "failed"
    assert "step2" not in checkpoint["completed_stages"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("require_approval", "yes"),
        ("require_approval", 1),
        ("approval_summary", 123),
    ],
)
def test_flow_spec_rejects_invalid_approval_fields(field: str, value: Any) -> None:
    data = _flow_data("approval-invalid")
    data["steps"][1][field] = value

    with pytest.raises(RelayError) as exc_info:
        parse_flow_spec(data)

    assert exc_info.value.code == "flow_spec_invalid"


def test_step_approval_fields_validate_against_schema() -> None:
    data = _flow_data("approval-valid")
    assert validate_against_schema(data, build_flow_schema()) == []
    spec = parse_flow_spec(data)
    assert spec.steps[0].require_approval is False
    assert spec.steps[0].approval_summary is None
    assert spec.steps[1].require_approval is True
    assert spec.steps[1].approval_summary == "Ship step 2"


def test_flow_spec_schema_has_zero_drift() -> None:
    expected = json.dumps(build_flow_schema(), indent=2, ensure_ascii=False) + "\n"
    static_path = Path(__file__).resolve().parents[1] / "docs" / "schemas" / "flow-spec.schema.json"
    assert static_path.read_bytes() == expected.encode("utf-8")


def test_direct_flow_run_require_approval_pauses_and_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELAYPASS_FAKE_SCRIPT", raising=False)
    state = tmp_path / "state"
    worker = agent("fake", allow_non_git=True)
    with pytest.raises(FlowApprovalPaused) as exc_info:
        with flow(tmp_path, state_dir=state, flow_id="direct-approval", persist=True) as ctx:
            ctx.run(worker, "do work", stage="gated", require_approval=True, approval_summary="Approve gated")
    paused = exc_info.value
    checkpoint = load_flow_checkpoint(state, "direct-approval")
    assert checkpoint["status"] == "waiting_approval"
    assert checkpoint["pending_approvals"] == {"gated": paused.approval_id}
    HubStore(state).decide_approval(paused.approval_id, approve=True)

    with flow(tmp_path, state_dir=state, resume_from="direct-approval") as ctx:
        result = ctx.run(worker, "do work", stage="gated", require_approval=True, approval_summary="Approve gated")

    assert result.ok
    checkpoint = load_flow_checkpoint(state, "direct-approval")
    assert checkpoint["status"] == "completed"
    assert checkpoint["pending_approvals"] == {}
