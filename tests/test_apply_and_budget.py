"""Regression tests for safe patch application and cycle budget circuit breakers."""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

import pytest

from relaypass import runner as runner_mod
from relaypass.apply import apply_job_patch, check_patch_overlaps
from relaypass.cli import main as cli_main
from relaypass.core import RelayError
from relaypass.hub_review import apply_external_review_to_job, normalize_external_review
from relaypass.hub_store import HubStore
from relaypass.store import JobStore
from relaypass.ui_api import action_annotations


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
    (repo / "src").mkdir()
    (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)


def _worktree_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[JobStore, Path, dict]:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({
            "session_id": "apply-session",
            "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        }),
    )
    result = runner_mod.start_job(
        store,
        cwd=repo,
        brief="Fix add",
        backend="fake",
        job_id="apply-job",
        allow_globs=["src/calc.py"],
        use_worktree=True,
        quiet=True,
    )
    return store, repo, result


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict]:
    code = cli_main(argv)
    return code, json.loads(capsys.readouterr().out)


def test_apply_check_lands_patch_and_accept_removes_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    store, repo, started = _worktree_job(tmp_path, monkeypatch)
    worktree = Path(started["worktree_path"])
    original = (repo / "src" / "calc.py").read_bytes()

    checked = apply_job_patch(store, job_id="apply-job", check_only=True)

    assert checked["clean"] is True and checked["applied"] is False
    assert checked["target_cwd"] == str(repo.resolve())
    assert (repo / "src" / "calc.py").read_bytes() == original
    assert "applied" not in store.load_job("apply-job")

    code, applied = _run_cli(
        ["apply", "--state-dir", str(store.root), "apply-job", "--accept", "--quiet"], capsys
    )

    assert code == 0
    assert applied["applied"] is True and applied["clean"] is True
    assert applied["state"] == "accepted" and applied["worktree_removed"] is True
    assert "return a + b" in (repo / "src" / "calc.py").read_text(encoding="utf-8")
    assert not worktree.exists()
    saved = store.load_job("apply-job")
    assert saved["applied"]["target_cwd"] == str(repo.resolve())
    assert saved["acceptance"]["worktree_removed"] is True


def test_apply_conflict_never_mutates_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store, repo, _ = _worktree_job(tmp_path, monkeypatch)
    conflict = b"def add(a, b):\n    return a * b\n"
    (repo / "src" / "calc.py").write_bytes(conflict)

    for check_only in (True, False):
        with pytest.raises(RelayError) as caught:
            apply_job_patch(store, job_id="apply-job", check_only=check_only)
        assert caught.value.code == "patch_apply_conflict"
        assert caught.value.details["job_id"] == "apply-job"
        assert caught.value.details["stderr"]
        assert (repo / "src" / "calc.py").read_bytes() == conflict
        assert store.load_job("apply-job")["state"] == "awaiting_review"


@pytest.mark.parametrize("state", ["cancelling", "cancelled", "reverted", "gate_failed"])
def test_apply_rejects_inapplicable_states(tmp_path: Path, state: str):
    store = JobStore(tmp_path / "state")
    store.create_job({"job_id": f"job-{state}", "state": state, "cwd": str(tmp_path)})

    with pytest.raises(RelayError) as caught:
        apply_job_patch(store, job_id=f"job-{state}")

    assert caught.value.code == "job_not_applicable"


def test_apply_rejects_missing_patch(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    store.create_job({"job_id": "missing-patch", "state": "awaiting_review", "cwd": str(tmp_path)})

    with pytest.raises(RelayError) as caught:
        apply_job_patch(store, job_id="missing-patch")

    assert caught.value.code == "patch_not_found"


def test_check_patch_overlaps_reports_sorted_job_ids(tmp_path: Path):
    store = JobStore(tmp_path / "state")
    for job_id, files in (
        ("job-b", ["src/shared.py", "src/b.py"]),
        ("job-a", ["src/a.py", "src/shared.py"]),
        ("job-c", ["src/c.py"]),
    ):
        store.create_job({"job_id": job_id, "touched_files": files})

    disjoint = check_patch_overlaps(store, ["job-a", "job-c"])
    overlap = check_patch_overlaps(store, ["job-b", "job-a", "job-c"])

    assert disjoint == {"job_ids": ["job-a", "job-c"], "has_overlaps": False, "overlaps": {}}
    assert overlap["has_overlaps"] is True
    assert overlap["overlaps"] == {"src/shared.py": ["job-a", "job-b"]}


@pytest.mark.parametrize(
    ("verdict", "findings"),
    [("CHANGES_REQUESTED", ["P1: gate failure still present"]), ("PASS", [])],
)
def test_apply_and_accept_fail_closed_after_external_review_on_gate_failed_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str, findings: list[str]
):
    store, repo, started = _worktree_job(tmp_path, monkeypatch)
    worktree = Path(started["worktree_path"])
    job = store.load_job("apply-job")
    job["state"] = "gate_failed"
    job["rounds"][-1]["gate"] = {**job["rounds"][-1].get("gate", {}), "passed": False}
    store.save_job(job)
    review = normalize_external_review(verdict=verdict, summary="External review", findings=findings)

    recorded = apply_external_review_to_job(
        store, job_id="apply-job", review=review, reviewer="external", review_id="rev-gate"
    )

    assert recorded["job_state"] == "gate_failed"
    assert store.load_job("apply-job")["state"] == "gate_failed"
    for call in (
        lambda: apply_job_patch(store, job_id="apply-job"),
        lambda: runner_mod.accept_job(store, job_id="apply-job"),
    ):
        with pytest.raises(RelayError) as caught:
            call()
        assert caught.value.code == "job_not_applicable"
    assert worktree.is_dir()
    assert "return a - b" in (repo / "src" / "calc.py").read_text(encoding="utf-8")


def test_xray_rework_on_gate_failed_worktree_job_preserves_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store, repo, started = _worktree_job(tmp_path, monkeypatch)
    worktree = Path(started["worktree_path"])
    job = store.load_job("apply-job")
    job["state"] = "gate_failed"
    job["rounds"][-1]["gate"] = {**job["rounds"][-1].get("gate", {}), "passed": False}
    store.save_job(job)
    hub = HubStore(store.root)
    hub.create_diff_annotation("apply-job", path="src/calc.py", line=2, comment="fix gate failure")

    submitted = action_annotations(store, hub, "apply-job", "annotations/submit-rework", {})

    assert submitted["ok"] is True
    assert store.load_job("apply-job")["state"] == "gate_failed"
    for call in (
        lambda: apply_job_patch(store, job_id="apply-job"),
        lambda: runner_mod.accept_job(store, job_id="apply-job"),
    ):
        with pytest.raises(RelayError) as caught:
            call()
        assert caught.value.code == "job_not_applicable"
    assert worktree.is_dir()
    assert "return a - b" in (repo / "src" / "calc.py").read_text(encoding="utf-8")


def test_apply_and_accept_fail_closed_on_enforced_verify_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store, _, started = _worktree_job(tmp_path, monkeypatch)
    worktree = Path(started["worktree_path"])
    job = store.load_job("apply-job")
    job["state"] = "verify_failed"
    job["enforce_verify"] = True
    job["last_verify"] = {"passed": False, "failed_commands": ["pytest -q"]}
    store.save_job(job)
    review = normalize_external_review(verdict="PASS", summary="External review")

    recorded = apply_external_review_to_job(
        store, job_id="apply-job", review=review, reviewer="external", review_id="rev-verify"
    )

    assert recorded["job_state"] == "verify_failed"
    for call in (
        lambda: apply_job_patch(store, job_id="apply-job"),
        lambda: runner_mod.accept_job(store, job_id="apply-job"),
    ):
        with pytest.raises(RelayError) as caught:
            call()
        assert caught.value.code == "job_not_applicable"
    assert worktree.is_dir()


def test_apply_and_accept_reject_unresolved_changes_requested_until_new_passing_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store, _, started = _worktree_job(tmp_path, monkeypatch)
    worktree = Path(started["worktree_path"])
    review = normalize_external_review(
        verdict="CHANGES_REQUESTED", summary="Fix blocking bug", findings=["P1: blocking bug"]
    )
    apply_external_review_to_job(
        store, job_id="apply-job", review=review, reviewer="external", review_id="rev-block"
    )
    assert store.load_job("apply-job")["state"] == "changes_requested"
    for call in (
        lambda: apply_job_patch(store, job_id="apply-job"),
        lambda: runner_mod.accept_job(store, job_id="apply-job"),
    ):
        with pytest.raises(RelayError) as caught:
            call()
        assert caught.value.code == "job_not_applicable"
    assert worktree.is_dir()

    job = store.load_job("apply-job")
    job["rounds"].append({
        **job["rounds"][-1],
        "round_index": len(job["rounds"]) + 1,
        "kind": "worker",
        "gate": {"passed": True},
    })
    job["state"] = "awaiting_review"
    store.save_job(job)

    applied = apply_job_patch(store, job_id="apply-job")
    accepted = runner_mod.accept_job(store, job_id="apply-job")
    assert applied["applied"] is True
    assert accepted["state"] == "accepted"
    assert not worktree.exists()


def test_apply_and_accept_succeed_after_passing_round_clears_gate_and_verify_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store, _, started = _worktree_job(tmp_path, monkeypatch)
    worktree = Path(started["worktree_path"])
    job = store.load_job("apply-job")
    job["state"] = "gate_failed"
    job["rounds"][-1]["gate"] = {**job["rounds"][-1].get("gate", {}), "passed": False}
    job["enforce_verify"] = True
    job["last_verify"] = {"passed": False}
    store.save_job(job)
    review = normalize_external_review(
        verdict="CHANGES_REQUESTED", summary="Fix gate", findings=["P1: fix gate"]
    )
    apply_external_review_to_job(
        store, job_id="apply-job", review=review, reviewer="external", review_id="rev-recover"
    )
    with pytest.raises(RelayError):
        apply_job_patch(store, job_id="apply-job")

    job = store.load_job("apply-job")
    job["rounds"].append({
        **job["rounds"][-1],
        "round_index": len(job["rounds"]) + 1,
        "kind": "worker",
        "gate": {"passed": True},
    })
    job["state"] = "awaiting_review"
    job["last_verify"] = {"passed": True}
    store.save_job(job)

    assert apply_job_patch(store, job_id="apply-job")["applied"] is True
    assert runner_mod.accept_job(store, job_id="apply-job")["state"] == "accepted"
    assert not worktree.exists()


def test_cycle_credit_budget_stops_before_reviewer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"response": "Done.\nRELAY_STATUS: DONE", "credits": 5.0}),
    )
    reviewer_calls: list[dict] = []
    monkeypatch.setattr(runner_mod, "review_job", lambda *args, **kwargs: reviewer_calls.append(kwargs))

    result = runner_mod.run_cycle(
        store, cwd=repo, brief="Fix", backend="fake", quiet=True, max_credits=4.0
    )

    assert result["state"] == "budget_exceeded"
    assert result["rounds_count"] == 1
    assert result["budget"] == {
        "exceeded": True,
        "reason": "max_credits",
        "total_credits": 5.0,
        "max_credits": 4.0,
        "total_cost_usd": None,
        "max_cost_usd": None,
    }
    assert reviewer_calls == []
    assert store.load_job(result["job_id"])["budget"]["exceeded"] is True


def test_cycle_cost_budget_stops_before_reviewer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"response": "Done.\nRELAY_STATUS: DONE", "cost_usd": 1.5}),
    )
    reviewer_calls: list[dict] = []
    monkeypatch.setattr(runner_mod, "review_job", lambda *args, **kwargs: reviewer_calls.append(kwargs))

    result = runner_mod.run_cycle(
        store, cwd=repo, brief="Fix", backend="fake", quiet=True, max_cost_usd=1.0
    )

    assert result["state"] == "budget_exceeded"
    assert result["budget"]["reason"] == "max_cost_usd"
    assert result["budget"]["total_cost_usd"] == 1.5
    assert result["budget"]["max_cost_usd"] == 1.0
    assert reviewer_calls == []


def test_review_spend_stops_before_fix_round(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    script = tmp_path / "review-budget.json"
    script.write_text(
        json.dumps([
            {"session_id": "budget-worker", "response": "Done.\nRELAY_STATUS: DONE", "credits": 1.0},
            {
                "expect_role": "reviewer",
                "response": "P1: issue.\nREVIEW_VERDICT: FAIL",
                "credits": 5.0,
            },
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    fix_calls: list[dict] = []
    monkeypatch.setattr(runner_mod, "reply_job", lambda *args, **kwargs: fix_calls.append(kwargs))

    result = runner_mod.run_cycle(
        store, cwd=repo, brief="Fix", backend="fake", quiet=True, max_credits=4.0, max_fix_rounds=1
    )

    assert result["state"] == "budget_exceeded"
    assert result["rounds_count"] == 2
    assert result["budget"]["total_credits"] == 6.0
    assert fix_calls == []


@pytest.mark.parametrize(
    "limits",
    [
        {"max_credits": 0},
        {"max_credits": -1.0},
        {"max_credits": math.nan},
        {"max_credits": math.inf},
        {"max_credits": True},
        {"max_cost_usd": 0},
        {"max_cost_usd": -1.0},
        {"max_cost_usd": math.nan},
        {"max_cost_usd": math.inf},
        {"max_cost_usd": False},
    ],
)
def test_cycle_rejects_invalid_budgets(tmp_path: Path, limits: dict):
    store = JobStore(tmp_path / "state")

    with pytest.raises(RelayError) as caught:
        runner_mod.run_cycle(store, cwd=tmp_path, brief="Fix", backend="fake", **limits)

    assert caught.value.code == "invalid_args"


def test_cli_cycle_budget_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"response": "Done.\nRELAY_STATUS: DONE", "credits": 5.0}),
    )

    code, result = _run_cli(
        [
            "cycle", "--state-dir", str(tmp_path / "state"), "--cwd", str(repo),
            "--backend", "fake", "--brief", "Fix", "--max-credits", "4", "--quiet",
        ],
        capsys,
    )

    assert code == 6
    assert result["state"] == "budget_exceeded"
    assert result["budget"]["exceeded"] is True
