"""CLI and administration regressions for persisted flow checkpoints."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from relaypass.cli import main as cli_main
from relaypass.events import save_flow_checkpoint
from relaypass.flows_admin import list_flows, prune_flows, show_flow
from relaypass.store import JobStore

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc).timestamp()


def _seed(state: Path, flow_id: str, updated_at: str, *, gates: list[bool] | None = None) -> dict[str, Any]:
    gates = [True] if gates is None else gates
    checkpoint = {
        "flow_id": flow_id,
        "cwd": str(state.parent / "workspace"),
        "created_at": "2026-12-01T00:00:00+00:00",
        "updated_at": updated_at,
        "resumed_from": None,
        "completed_stages": {f"stage-{index}": {"job_id": f"job-{index}", "state": "completed"} for index in range(len(gates))},
        "trace": [{"stage": f"stage-{index}", "gate_passed": passed} for index, passed in enumerate(gates)],
    }
    save_flow_checkpoint(state, checkpoint)
    return checkpoint


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    rc = cli_main(argv)
    return rc, json.loads(capsys.readouterr().out)


def test_flows_list_is_newest_first_limited_and_reports_corrupt(tmp_path: Path) -> None:
    state = tmp_path / "state"
    _seed(state, "flow-old", "2026-12-01T00:00:00+00:00", gates=[True, False])
    _seed(state, "flow-new", "2026-12-11T00:00:00+00:00", gates=[True, True])
    _seed(state, "flow-mid", "2026-12-06T00:00:00+00:00")
    corrupt = state / "flows" / "flow-corrupt" / "flow.json"
    corrupt.parent.mkdir(parents=True)
    corrupt.write_text("{not-json", encoding="utf-8")

    result = list_flows(JobStore(state), limit=2)

    assert [flow["flow_id"] for flow in result["flows"]] == ["flow-new", "flow-mid"]
    assert result["flows"][0]["completed_stages"] == 2
    assert result["flows"][0]["steps"] == 2
    assert result["flows"][0]["all_gates_passed"] is True
    assert [item["flow_id"] for item in result["skipped"]] == ["flow-corrupt"]
    assert result["skipped"][0]["reason"]

    complete = list_flows(JobStore(state))
    old = next(flow for flow in complete["flows"] if flow["flow_id"] == "flow-old")
    assert old["all_gates_passed"] is False


def test_flows_show_returns_checkpoint_and_resume_hint(tmp_path: Path) -> None:
    state = tmp_path / "state"
    checkpoint = _seed(state, "flow-show", "2026-12-11T00:00:00+00:00")

    result = show_flow(JobStore(state), "flow-show")

    assert result == {
        **checkpoint,
        "resume_hint": f'flow({checkpoint["cwd"]}, resume_from="flow-show")',
    }


def test_flows_show_rejects_traversal_and_missing_ids_via_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    for flow_id, code in (("../outside", "invalid_flow_id"), ("missing", "flow_not_found")):
        rc, result = _run_cli(["flows", "show", flow_id, "--state-dir", str(state)], capsys)
        assert rc == 1
        assert result["error"]["code"] == code


def test_flows_prune_keep_last_dry_run_then_delete(tmp_path: Path) -> None:
    state = tmp_path / "state"
    for flow_id, day in (("flow-old", "01"), ("flow-mid", "06"), ("flow-new", "11")):
        _seed(state, flow_id, f"2026-12-{day}T00:00:00+00:00")
    store = JobStore(state)

    preview = prune_flows(store, keep_last=1, dry_run=True, now=NOW)

    assert preview == {
        "deleted": [],
        "would_delete": ["flow-mid", "flow-old"],
        "kept": 1,
        "dry_run": True,
    }
    assert all((state / "flows" / flow_id).is_dir() for flow_id in ("flow-old", "flow-mid", "flow-new"))

    deleted = prune_flows(store, keep_last=1, now=NOW)

    assert deleted == {"deleted": ["flow-mid", "flow-old"], "kept": 1, "dry_run": False}
    assert [path.name for path in (state / "flows").iterdir()] == ["flow-new"]


def test_flows_prune_older_than_and_combined_policy(tmp_path: Path) -> None:
    state = tmp_path / "state"
    for flow_id, day in (("flow-old", "01"), ("flow-mid", "10"), ("flow-new", "11")):
        _seed(state, flow_id, f"2026-12-{day}T00:00:00+00:00")
    store = JobStore(state)

    aged = prune_flows(store, older_than_days=2, dry_run=True, now=NOW)
    assert aged["would_delete"] == ["flow-old"]
    assert aged["kept"] == 2

    combined = prune_flows(store, keep_last=2, older_than_days=1, dry_run=True, now=NOW)
    assert combined["would_delete"] == ["flow-mid", "flow-old"]
    assert combined["kept"] == 1


def test_flows_prune_requires_a_policy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    _seed(state, "flow-safe", "2026-12-11T00:00:00+00:00")

    rc, result = _run_cli(["flows", "prune", "--state-dir", str(state)], capsys)

    assert rc == 1
    assert result["error"]["code"] == "invalid_args"
    assert (state / "flows" / "flow-safe" / "flow.json").is_file()


def test_flows_prune_refuses_linked_checkpoint_directory(tmp_path: Path) -> None:
    state = tmp_path / "state"
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    flows = state / "flows"
    flows.mkdir(parents=True)
    try:
        (flows / "flow-link").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are not available")

    result = prune_flows(JobStore(state), keep_last=0)

    assert result["deleted"] == []
    assert marker.read_text(encoding="utf-8") == "keep"
    assert (flows / "flow-link").is_symlink()


def test_flows_list_and_prune_cli_use_state_dir(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    _seed(state, "flow-cli", "2026-12-11T00:00:00+00:00")

    rc, listed = _run_cli(["flows", "list", "--state-dir", str(state), "--pretty"], capsys)
    assert rc == 0
    assert listed["flows"][0]["flow_id"] == "flow-cli"

    rc, pruned = _run_cli(
        ["flows", "prune", "--keep-last", "0", "--dry-run", "--state-dir", str(state)], capsys
    )
    assert rc == 0
    assert pruned["would_delete"] == ["flow-cli"]
    assert (state / "flows" / "flow-cli" / "flow.json").is_file()
