"""Offline tests for parallel multi-reviewer run_cycle support."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from typing import Any, Callable

import pytest

from relaypass import runner_cycle as cycle_mod
from relaypass import runner_cycle_multi as multi_mod
from relaypass import runner_cycle_review as review_mod
from relaypass.adapters import get_adapter as _real_get_adapter
from relaypass.adapters.fake import FakeAdapter
from relaypass.core import RelayError, RoundResult
from relaypass.policy import capture_snapshot as _real_capture_snapshot, run_verify_commands as _real_run_verify
from relaypass.runner_common import (
    _compact_payload as _real_compact_payload,
    _save_round_job as _real_save_round_job,
    _sync_worktree_patch as _real_sync_worktree_patch,
)
from relaypass.runner_cycle import run_cycle
from relaypass.runner_cycle_multi import merge_blocking_findings
from relaypass.runner_worker import reply_job as _real_reply_job, start_job as _real_start_job
from relaypass.store import JobStore

_REAL_REVIEW_JOB = cycle_mod.review_job
WORKER = "Implemented.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: changed src/app.py"
REVIEW_PASS = "Looks good.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean"
ALLOW = ["src/**"]


@pytest.fixture(autouse=True)
def _restore_runner_bindings():
    cycle_mod.get_adapter = _real_get_adapter
    cycle_mod.capture_snapshot = _real_capture_snapshot
    cycle_mod.run_verify_commands = _real_run_verify
    cycle_mod.reply_job = _real_reply_job
    cycle_mod.start_job = _real_start_job
    cycle_mod._compact_payload = _real_compact_payload
    cycle_mod._save_round_job = _real_save_round_job
    cycle_mod._sync_worktree_patch = _real_sync_worktree_patch
    cycle_mod.review_job = _REAL_REVIEW_JOB
    review_mod.get_adapter = _real_get_adapter
    review_mod.capture_snapshot = _real_capture_snapshot
    review_mod._compact_payload = _real_compact_payload
    review_mod._save_round_job = _real_save_round_job
    review_mod._sync_worktree_patch = _real_sync_worktree_patch
    yield


def _init_repo(repo: Path) -> None:
    (repo / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
    (repo / "src" / "app.py").write_text("value = 0\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial"], check=True)


def _worker_step(index: int) -> dict[str, Any]:
    return {
        "session_id": "worker-s1",
        "writes": {"src/app.py": f"value = {index}\n"},
        "response": WORKER,
    }


def _install_router(
    monkeypatch: pytest.MonkeyPatch,
    router: Callable[[str, str, str, str | None, str | None], dict[str, Any]],
    calls: list[dict[str, Any]] | None = None,
) -> None:
    lock = threading.Lock()

    def run_round(
        self: FakeAdapter,
        *,
        prompt: str,
        cwd: Path,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
        round_dir: Path,
        timeout: int,
        **_extra: Any,
    ) -> RoundResult:
        step = router(prompt, role, model, effort, resume_session_id)
        if calls is not None:
            with lock:
                calls.append(
                    {
                        "prompt": prompt,
                        "role": role,
                        "model": model,
                        "effort": effort,
                        "resume": resume_session_id,
                    }
                )
        for rel, content in (step.get("writes") or {}).items():
            fp = cwd / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8", newline="\n")
        if step.get("raise_error"):
            code, msg = step["raise_error"]
            raise RelayError(str(code), str(msg))
        response = str(step.get("response") or "")
        (round_dir / "stdout.log").write_text(response, encoding="utf-8", newline="\n")
        return RoundResult(
            backend="fake",
            model=model,
            effort=effort,
            role=role,
            native_session_id=resume_session_id or step.get("session_id") or "sess-fake",
            response_text=response,
            exit_code=0,
            duration_ms=int(step.get("duration_ms", 5)),
            credits=step.get("credits"),
            cost_usd=step.get("cost_usd"),
        )

    monkeypatch.setattr(FakeAdapter, "run_round", run_round)


def _run_cycle(store: JobStore, repo: Path, events: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "cwd": repo,
        "brief": "Fix app",
        "backend": "fake",
        "allow_globs": ALLOW,
        "max_fix_rounds": 1,
        "review": True,
        "quiet": True,
        "on_event": events.append,
    }
    kwargs.update(extra)
    return run_cycle(store, **kwargs)


def _typed(events: list[dict[str, Any]], event_type: str) -> list[dict[str, Any]]:
    return [event for event in events if event["event"] == event_type]


TESTS_PASS_FAIL = [
    {"backend": "fake", "model": "arch", "label": "architect"},
    {"backend": "fake", "model": "senior", "label": "senior"},
]


def test_two_reviewers_both_pass_runs_concurrently_and_records_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    barrier = threading.Barrier(2, timeout=10)
    calls: list[dict[str, Any]] = []
    worker_count = 0
    lock = threading.Lock()

    def router(prompt: str, role: str, model: str, effort: str | None, resume: str | None) -> dict[str, Any]:
        nonlocal worker_count
        if role == "worker":
            with lock:
                worker_count += 1
                index = worker_count
            return _worker_step(index)
        barrier.wait()
        return {"response": f"Looks good ({model}).\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: {model} clean"}

    _install_router(monkeypatch, router, calls)
    events: list[dict[str, Any]] = []
    store = JobStore(tmp_path / "state", max_concurrent=2)
    result = _run_cycle(store, repo, events, reviewers=TESTS_PASS_FAIL)

    assert result["state"] == "ready_for_final_review" and result["ready_for_final_review"] is True
    job = JobStore(tmp_path / "state").load_job(result["job_id"])
    assert [r["kind"] for r in job["rounds"]] == ["worker", "review", "review"]
    reviews = result["last_review"]["reviews"]
    assert [(r["label"], r["round_index"], r["verdict"]) for r in reviews] == [
        ("architect", 2, "PASS"),
        ("senior", 3, "PASS"),
    ]
    assert [r["model"] for r in reviews] == ["arch", "senior"]
    assert reviews[0]["backend"] == "fake" and reviews[0]["effort"] == "high"
    assert all(Path(r["report_path"]).is_file() for r in reviews)
    assert len({str(Path(r["report_path"]).parent) for r in reviews}) == 2
    assert result["last_review"]["blocking_findings"] == []
    report_path = Path(result["last_review"]["report_path"])
    assert report_path.name == "multi_review_report.md" and report_path.is_file()
    assert report_path.parent == Path(job["rounds"][-1]["artifacts_dir"])
    reviewer_calls = [c for c in calls if c["role"] == "reviewer"]
    assert sorted(c["model"] for c in reviewer_calls) == ["arch", "senior"]
    assert [e["round_index"] for e in _typed(events, "review_started")] == [2, 3]
    reviewer_gates = [e for e in _typed(events, "gate_checked") if e["role"] == "reviewer"]
    assert [e["round_index"] for e in reviewer_gates] == [2, 3]
    assert [e["verdict"] for e in _typed(events, "review_completed")] == ["PASS", "PASS"]


def test_pass_fail_triggers_fix_round_with_only_labeled_blocking_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    worker_prompts: list[str] = []
    review_counts = {"arch": 0, "senior": 0}
    lock = threading.Lock()

    def router(prompt: str, role: str, model: str, effort: str | None, resume: str | None) -> dict[str, Any]:
        if role == "worker":
            with lock:
                worker_prompts.append(prompt)
                index = len(worker_prompts)
            return _worker_step(index)
        with lock:
            review_counts[model] += 1
            count = review_counts[model]
        if model == "senior" and count == 1:
            response = (
                "## Findings\n"
                "- [P1] senior: missing validation in src/app.py:2\n"
                "- [P3] advisory: rename helper for clarity\n"
                "REVIEW_VERDICT: FAIL\n"
                "REVIEW_SUMMARY: one blocking bug"
            )
            return {"response": response}
        return {"response": f"Looks good ({model}).\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: {model} clean"}

    _install_router(monkeypatch, router)
    events: list[dict[str, Any]] = []
    store = JobStore(tmp_path / "state", max_concurrent=2)
    result = _run_cycle(store, repo, events, reviewers=TESTS_PASS_FAIL)

    assert result["state"] == "ready_for_final_review"
    assert len(worker_prompts) == 2
    fix_prompt = worker_prompts[1]
    assert "Fix ONLY the blocking P0/P1/P2 defects below" in fix_prompt
    assert "[senior]" in fix_prompt and "missing validation in src/app.py:2" in fix_prompt
    assert "[P3]" not in fix_prompt and "rename helper" not in fix_prompt
    job = JobStore(tmp_path / "state").load_job(result["job_id"])
    assert [r["kind"] for r in job["rounds"]] == ["worker", "review", "review", "worker", "review", "review"]
    assert [job["rounds"][i]["round_index"] for i in (1, 2, 4, 5)] == [2, 3, 5, 6]
    assert [job["rounds"][i]["parsed"]["status"] for i in (1, 2)] == ["PASS", "FAIL"]
    reviews = result["last_review"]["reviews"]
    assert [(r["label"], r["round_index"], r["verdict"]) for r in reviews] == [
        ("architect", 5, "PASS"),
        ("senior", 6, "PASS"),
    ]


def test_fail_fail_merges_dedupes_and_labels_blocking_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    worker_count = 0
    lock = threading.Lock()

    def router(prompt: str, role: str, model: str, effort: str | None, resume: str | None) -> dict[str, Any]:
        nonlocal worker_count
        if role == "worker":
            with lock:
                worker_count += 1
                return _worker_step(worker_count)
        if model == "arch":
            return {
                "response": (
                    "## Findings\n"
                    "- P1: duplicate bug in src/app.py:2\n"
                    "- P1: arch-only bug in src/app.py:3\n"
                    "REVIEW_VERDICT: FAIL\n"
                    "REVIEW_SUMMARY: two bugs"
                )
            }
        return {
            "response": (
                "## Findings\n"
                "- p1: DUPLICATE BUG in src/app.py:2\n"
                "- P1: senior-only bug in src/app.py:4\n"
                "REVIEW_VERDICT: FAIL\n"
                "REVIEW_SUMMARY: two bugs"
            )
        }

    _install_router(monkeypatch, router)
    store = JobStore(tmp_path / "state", max_concurrent=2)
    result = _run_cycle(store, repo, [], reviewers=TESTS_PASS_FAIL, max_fix_rounds=0)

    assert result["state"] == "review_failed"
    assert result["last_review"]["verdict"] == "FAIL"
    blocking = result["last_review"]["blocking_findings"]
    assert len(blocking) == 3
    assert blocking[0].startswith("[architect] P1: duplicate bug in src/app.py:2")
    assert any(item.startswith("[architect] P1: arch-only bug in src/app.py:3") for item in blocking)
    assert any(item.startswith("[senior] P1: senior-only bug in src/app.py:4") for item in blocking)
    assert sum("duplicate bug" in item.casefold() for item in blocking) == 1
    assert Path(result["last_review"]["report_path"]).is_file()


def test_merge_blocking_findings_normalizes_dedupes_and_defaults_label() -> None:
    outcomes: list[Any] = [
        {
            "label": "arch",
            "status": "FAIL",
            "response_text": "## Findings\n- P1: Foo   bar\n- P3: advisory\nREVIEW_VERDICT: FAIL",
        },
        {
            "backend": "fake",
            "model": "m",
            "status": "FAIL",
            "response_text": "+ p1: foo bar\n* P2: other\nREVIEW_VERDICT: FAIL",
        },
        {"label": "pass", "status": "PASS", "response_text": "- P1: ignored\nREVIEW_VERDICT: PASS"},
    ]
    assert merge_blocking_findings(outcomes) == ["[arch] P1: Foo bar", "[fake/m] P2: other"]


def test_pass_fail_with_zero_fix_rounds_returns_review_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    worker_count = 0
    lock = threading.Lock()

    def router(prompt: str, role: str, model: str, effort: str | None, resume: str | None) -> dict[str, Any]:
        nonlocal worker_count
        if role == "worker":
            with lock:
                worker_count += 1
                return _worker_step(worker_count)
        if model == "senior":
            return {"response": "## Findings\n- P1: broken logic in src/app.py:2\nREVIEW_VERDICT: FAIL\nREVIEW_SUMMARY: bug"}
        return {"response": REVIEW_PASS}

    _install_router(monkeypatch, router)
    store = JobStore(tmp_path / "state", max_concurrent=2)
    result = _run_cycle(store, repo, [], reviewers=TESTS_PASS_FAIL, max_fix_rounds=0)

    assert result["state"] == "review_failed"
    assert result["last_review"]["verdict"] == "FAIL"
    assert worker_count == 1
    job = JobStore(tmp_path / "state").load_job(result["job_id"])
    assert [r["kind"] for r in job["rounds"]] == ["worker", "review", "review"]
    assert [r["verdict"] for r in result["last_review"]["reviews"]] == ["PASS", "FAIL"]


def test_reviewer_file_mutation_fails_closed_with_gate_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    worker_count = 0
    lock = threading.Lock()

    def router(prompt: str, role: str, model: str, effort: str | None, resume: str | None) -> dict[str, Any]:
        nonlocal worker_count
        if role == "worker":
            with lock:
                worker_count += 1
                return _worker_step(worker_count)
        if model == "senior":
            return {"writes": {"src/app.py": "value = 999\n"}, "response": REVIEW_PASS}
        return {"response": REVIEW_PASS}

    _install_router(monkeypatch, router)
    store = JobStore(tmp_path / "state", max_concurrent=2)
    result = _run_cycle(store, repo, [], reviewers=TESTS_PASS_FAIL, max_fix_rounds=0)

    assert result["state"] == "gate_failed"
    assert result["last_review"]["verdict"] == "FAIL"
    assert result["last_review"]["gate_passed"] is False
    assert result["last_review"]["gate_violations"]
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == "value = 999\n"


@pytest.mark.parametrize(
    ("senior_response", "expected_state", "expected_verdict", "field", "needle"),
    [
        (
            "Need details.\nREVIEW_VERDICT: NEED_INPUT\nREVIEW_SUMMARY: need input\nRELAY_QUESTION: which schema?",
            "need_input",
            "NEED_INPUT",
            "question",
            "which schema?",
        ),
        (
            "Cannot proceed.\nREVIEW_VERDICT: BLOCKED\nREVIEW_SUMMARY: blocked\nRELAY_REASON: policy conflict",
            "blocked",
            "BLOCKED",
            "reason",
            "policy conflict",
        ),
    ],
)
def test_pass_with_need_input_or_blocked_aggregates_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    senior_response: str,
    expected_state: str,
    expected_verdict: str,
    field: str,
    needle: str,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    worker_count = 0
    lock = threading.Lock()

    def router(prompt: str, role: str, model: str, effort: str | None, resume: str | None) -> dict[str, Any]:
        nonlocal worker_count
        if role == "worker":
            with lock:
                worker_count += 1
                return _worker_step(worker_count)
        if model == "senior":
            return {"response": senior_response}
        return {"response": REVIEW_PASS}

    _install_router(monkeypatch, router)
    store = JobStore(tmp_path / "state", max_concurrent=2)
    result = _run_cycle(store, repo, [], reviewers=TESTS_PASS_FAIL, max_fix_rounds=0)

    assert result["state"] == expected_state
    assert result["last_review"]["verdict"] == expected_verdict
    assert needle in result["last_review"][field]
    assert [r["verdict"] for r in result["last_review"]["reviews"]] == ["PASS", expected_verdict]


def test_single_reviewer_entry_delegates_to_single_review_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setattr(FakeAdapter, "supports_reviewer_resume", True, raising=False)
    calls: list[dict[str, Any]] = []
    worker_count = 0
    reviewer_count = 0
    lock = threading.Lock()

    def boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("multi-reviewer path must not be used for a single reviewer")

    monkeypatch.setattr(multi_mod, "review_job_multi", boom)

    def router(prompt: str, role: str, model: str, effort: str | None, resume: str | None) -> dict[str, Any]:
        nonlocal worker_count, reviewer_count
        if role == "worker":
            with lock:
                worker_count += 1
                return _worker_step(worker_count)
        with lock:
            reviewer_count += 1
            count = reviewer_count
        if count == 1:
            return {
                "session_id": "rev-s1",
                "response": "## Findings\n- P1: off-by-one in src/app.py:2\nREVIEW_VERDICT: FAIL\nREVIEW_SUMMARY: bug",
            }
        return {"response": REVIEW_PASS}

    _install_router(monkeypatch, router, calls)
    store = JobStore(tmp_path / "state", max_concurrent=2)
    result = _run_cycle(
        store,
        repo,
        [],
        reviewers=[{"backend": "fake", "model": "arch", "label": "architect"}],
    )

    assert result["state"] == "ready_for_final_review"
    job = JobStore(tmp_path / "state").load_job(result["job_id"])
    assert [r["kind"] for r in job["rounds"]] == ["worker", "review", "worker", "review"]
    reviewer_calls = [c for c in calls if c["role"] == "reviewer"]
    assert [c["resume"] for c in reviewer_calls] == [None, "rev-s1"]
    assert result["last_review"]["resumed"] is True
    assert "reviews" not in result["last_review"]


def test_reviewers_validation_errors(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    base: dict[str, Any] = {
        "cwd": repo,
        "brief": "Fix app",
        "backend": "fake",
        "allow_globs": ALLOW,
        "quiet": True,
    }
    with pytest.raises(RelayError) as empty:
        run_cycle(store, reviewers=[], **base)
    assert empty.value.code == "invalid_args"
    assert empty.value.message == "reviewers must be a non-empty list when provided"
    with pytest.raises(RelayError) as conflict:
        run_cycle(
            store,
            reviewers=[{"backend": "fake"}, {"backend": "fake"}],
            reviewer_backend="fake",
            **base,
        )
    assert conflict.value.code == "conflicting_args"
    assert conflict.value.message == "cannot combine reviewer_backend with reviewers"
    with pytest.raises(RelayError) as invalid_entry:
        run_cycle(store, reviewers=[{"backend": "  "}], **base)
    assert invalid_entry.value.code == "invalid_args"
    assert store.list_jobs() == []
