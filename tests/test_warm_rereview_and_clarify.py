"""Offline tests for warm Stage 2 re-review, incremental fix diffs, trailer clarification, and gate_details."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from relaypass import runner as runner_mod
from relaypass import runner_rereview as rr
from relaypass.adapters import get_adapter, list_backends
from relaypass.adapters.base import BackendAdapter
from relaypass.adapters.fake import FakeAdapter
from relaypass.adapters.qoder import QoderAdapter
from relaypass.core import RelayError
from relaypass.runner_common import _compact_payload
from relaypass.runner_cycle import _review_fix_prompt
from relaypass.store import JobStore

WORKER = "Implemented.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: changed src/app.py"
REVIEW_FAIL = "P1: off-by-one in src/app.py:3\nREVIEW_VERDICT: FAIL\nREVIEW_SUMMARY: one blocking bug"
REVIEW_PASS = "Looks good.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean"
NO_TRAILER = "I finished reading the diff; everything seems acceptable.\nREVIEW_SUMMARY: looks fine"
ALLOW = ["src/**"]


# --- helpers -----------------------------------------------------------------------------------


def _write_script(path: Path, steps: list[dict[str, Any]]) -> Path:
    path.write_text(json.dumps(steps), encoding="utf-8")
    return path


def _init_repo(repo: Path) -> None:
    (repo / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)
    (repo / "src" / "app.py").write_text("value = 0\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial"], check=True)


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record every FakeAdapter.run_round invocation (prompt, role, resume id) before delegating."""
    recorded: list[dict[str, Any]] = []
    original = FakeAdapter.run_round

    def run_round(self: FakeAdapter, **kwargs: Any) -> Any:
        recorded.append(
            {
                "prompt": kwargs["prompt"],
                "role": kwargs["role"],
                "resume": kwargs["resume_session_id"],
                "model": kwargs["model"],
                "effort": kwargs["effort"],
            }
        )
        return original(self, **kwargs)

    monkeypatch.setattr(FakeAdapter, "run_round", run_round)
    return recorded


@pytest.fixture
def resume_capable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(FakeAdapter, "supports_reviewer_resume", True, raising=False)


def _cycle_steps(*, second_review: dict[str, Any], first_review: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return [
        {"session_id": "worker-session-1", "writes": {"src/app.py": "value = 1\n"}, "response": WORKER},
        {"session_id": "review-session-1", "expect_role": "reviewer", "response": REVIEW_FAIL, **(first_review or {})},
        {"expect_resume": True, "writes": {"src/app.py": "value = 2\n"}, "response": WORKER},
        {"expect_role": "reviewer", "response": REVIEW_PASS, **second_review},
    ]


def _run_cycle(store: JobStore, repo: Path, events: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return runner_mod.run_cycle(
        store, cwd=repo, brief="Fix app", backend="fake", allow_globs=ALLOW, max_fix_rounds=1, review=True,
        quiet=True, on_event=events.append, **extra,
    )


def _typed(events: list[dict[str, Any]], event_type: str) -> list[dict[str, Any]]:
    return [event for event in events if event["event"] == event_type]


# --- 1. adapter capability flag ----------------------------------------------------------------


def test_supports_reviewer_resume_is_opt_in_per_adapter() -> None:
    assert BackendAdapter.supports_reviewer_resume is False
    assert QoderAdapter.supports_reviewer_resume is True
    assert get_adapter("qoder").supports_reviewer_resume is True
    for name in list_backends(include_fake=True):
        adapter = get_adapter(name)
        assert adapter.supports_reviewer_resume is (name == "qoder"), name


# --- 2. blocking-only fix prompt ---------------------------------------------------------------


def test_review_fix_prompt_feeds_only_blocking_findings(tmp_path: Path) -> None:
    report = tmp_path / "report.md"
    report.write_text(
        "## Findings\n"
        "- P1: null dereference in src/a.py:12\n"
        "- **[P2]**: race condition in src/b.py:30\n"
        "- P3: consider renaming the helper for clarity\n"
        "* [HIGH]: unsafe deserialization in src/c.py:8\n"
        "1. MEDIUM: missing input validation\n"
        "Prose that mentions P0 and P1 in passing without being a finding.\n"
        "```python\n- P1: fenced pseudo-finding\n```\n"
        "~~~\n- BLOCKER: fenced too\n~~~\n"
        "REVIEW_VERDICT: FAIL\n",
        encoding="utf-8",
    )
    prompt = _review_fix_prompt({"last_review": {"report_path": str(report)}}, 1, 2)
    assert "Fix ONLY the blocking P0/P1/P2 defects above" in prompt
    assert "do NOT spend turns refactoring or addressing non-blocking P3 advisory suggestions" in prompt
    for finding in ("P1: null dereference", "race condition in src/b.py:30", "unsafe deserialization", "missing input validation"):
        assert finding in prompt
    assert "P1: null dereference" in prompt
    assert "P3: consider renaming" not in prompt
    assert "fenced" not in prompt and "Prose that mentions" not in prompt
    assert "auto-fix attempt 1/2" in prompt and "RELAY_STATUS: NEED_INPUT" in prompt


def test_review_fix_prompt_falls_back_to_raw_report_when_unstructured(tmp_path: Path) -> None:
    report = tmp_path / "report.md"
    report.write_text("The module is broken in subtle ways; please rewrite it.\nREVIEW_VERDICT: FAIL\n", encoding="utf-8")
    prompt = _review_fix_prompt({"last_review": {"report_path": str(report)}}, 1, 1)
    assert "The module is broken in subtle ways" in prompt
    assert "Address every real P0/P1 issue below" in prompt
    assert "Fix ONLY the blocking" not in prompt
    assert _review_fix_prompt({}, 1, 1).startswith("The independent reviewer returned FAIL")


def test_extract_blocking_findings_shapes() -> None:
    text = "- p2: lower-case severity\n- P3: advisory\n- LOW: nit\n- P10: not a severity\n- P1-ish: nope\n- [BLOCKER] yes"
    assert rr.extract_blocking_findings(text) == ["- p2: lower-case severity", "- [BLOCKER] yes"]
    assert rr.extract_blocking_findings("") == []
    assert rr.extract_blocking_findings("```\n- P1: x\n```\n- P1: y\n") == ["- P1: y"]


# --- 3. incremental fix diff -------------------------------------------------------------------


def test_capture_text_files_skips_unreadable_entries(tmp_path: Path) -> None:
    (tmp_path / "ok.txt").write_text("héllo\n", encoding="utf-8", newline="\n")
    (tmp_path / "bin.dat").write_bytes(b"a\x00b")
    (tmp_path / "latin.txt").write_bytes("caf\xe9".encode("latin-1"))
    (tmp_path / "big.txt").write_text("x" * 20, encoding="utf-8")
    names = ["ok.txt", "missing.txt", "bin.dat", "latin.txt", "big.txt", "../escape.txt"]
    assert rr.capture_text_files(tmp_path, names, max_file_bytes=10) == {"ok.txt": "héllo\n"}
    assert rr.capture_text_files(tmp_path, names) == {"ok.txt": "héllo\n", "big.txt": "x" * 20}


def test_build_incremental_fix_diff_covers_only_fix_round_edits(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("one\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("x\n", encoding="utf-8")
    (tmp_path / "d.txt").write_text("untouched\n", encoding="utf-8")
    before = rr.capture_text_files(tmp_path, ["a.py", "b.txt", "d.txt"])
    (tmp_path / "a.py").write_text("one\ntwo\n", encoding="utf-8")
    (tmp_path / "c.py").write_text("new\n", encoding="utf-8")
    (tmp_path / "b.txt").unlink()
    diff = rr.build_incremental_fix_diff(before, tmp_path, ["a.py", "b.txt", "c.py", "d.txt"])
    assert "--- a/a.py\n+++ b/a.py" in diff and "+two" in diff and "-one" not in diff
    assert "--- a/c.py\n+++ b/c.py" in diff and "+new" in diff
    assert "--- a/b.txt\n+++ b/b.txt" in diff and "-x" in diff
    assert "d.txt" not in diff and "untouched" not in diff
    assert len(rr.build_incremental_fix_diff(before, tmp_path, ["a.py"], max_chars=10)) == 10


def test_build_incremental_fix_diff_falls_back_to_git_excerpt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.py").write_text("same\n", encoding="utf-8")
    before = rr.capture_text_files(tmp_path, ["a.py"])
    seen: list[dict[str, Any]] = []

    def fake_git_diff(cwd: Path, touched: list[str], **kwargs: Any) -> str:
        seen.append({"cwd": cwd, "touched": touched, **kwargs})
        return "(git excerpt)"

    monkeypatch.setattr(rr, "git_diff_excerpt", fake_git_diff)
    result = rr.build_incremental_fix_diff(before, tmp_path, ["a.py"], base_head="abc123")
    assert result == "(git excerpt)"
    assert seen == [{"cwd": tmp_path, "touched": ["a.py"], "max_chars": 14000, "base_head": "abc123"}]


# --- prompt builders and session lookup --------------------------------------------------------


def test_warm_prompt_embeds_diff_checklist_and_anti_goalpost_rule() -> None:
    fix_diff = "```py\n+patched\n```"
    prompt = rr.build_warm_rereview_prompt(
        ["P1: bug"], fix_summary="fixed the bug", fix_diff=fix_diff, verify_summary="- PASS: pytest",
        deny_globs=["secrets/**"], round_index=3,
    )
    assert prompt.startswith("[relaypass review round 3 — warm re-review")
    assert "secrets/**" in prompt and "- [ ] P1: bug" in prompt
    assert "fixed the bug" in prompt and "+patched" in prompt and "- PASS: pytest" in prompt
    assert "````diff" in prompt and "Do NOT move the goalposts" in prompt
    assert "downgraded to P3" in prompt and "REVIEW_VERDICT: PASS | FAIL | NEED_INPUT | BLOCKED" in prompt
    assert "Do NOT edit, create, or delete any files" in prompt
    block = rr.build_prior_review_block([])
    assert "(none extracted)" in block and "Fix Summary" not in block and "Incremental Fix Diff" not in block


def test_clarify_prompt_is_one_read_only_trailer_turn() -> None:
    prompt = rr.build_clarify_trailer_prompt(["vendor/**"])
    assert "REVIEW_VERDICT: PASS | FAIL | NEED_INPUT | BLOCKED" in prompt
    assert "REVIEW_SUMMARY:" in prompt and "strictly read-only" in prompt and "vendor/**" in prompt
    assert "Without re-auditing" in prompt and "review_clarify" not in prompt
    assert "vendor/**" not in rr.build_clarify_trailer_prompt()


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("qoder_session_mismatch", True), ("qoder_session_invalid", True), ("qoder_timeout", True),
        ("qoder_nonzero_exit", True), ("qoder_result_invalid", True), ("qoder_output_truncated", True),
        ("qoder_model_unavailable", True), ("process_spawn_failed", True),
        ("effort_downgraded", False), ("job_cancelled", False), ("qoder_tool_leak", False),
        ("policy_violation", False), ("invalid_args", False), ("timeout", False), ("fake_assert_resume", False),
    ],
)
def test_is_warm_resume_degradable_error(code: str, expected: bool) -> None:
    assert rr.is_warm_resume_degradable_error(RelayError(code, "x")) is expected


def test_find_resumable_review_session_matches_backend_model_effort(tmp_path: Path) -> None:
    older = tmp_path / "older.md"
    latest = tmp_path / "latest.md"
    older.write_text("- P1: older\n", encoding="utf-8")
    latest.write_text("- P1: latest\n", encoding="utf-8")
    base = {"kind": "review", "backend": "fake", "model": "fake-reviewer", "effort": "high"}
    rounds = [
        {**base, "native_session_id": "sid-old", "response_path": str(older)},
        {"kind": "review_clarify", "backend": "fake", "model": "fake-reviewer", "native_session_id": "sid-x"},
        {**base, "effort": "low", "native_session_id": "sid-low", "response_path": str(latest)},
        {**base, "native_session_id": "  ", "response_path": str(latest)},
    ]
    assert rr.find_resumable_review_session({"rounds": rounds}, backend="fake", model="fake-reviewer", effort="high") == (
        "sid-old", "- P1: older\n"
    )
    assert rr.find_resumable_review_session({"rounds": rounds[2:]}, backend="fake", model="fake-reviewer", effort="high") == (
        None, "- P1: latest\n"
    )
    assert rr.find_resumable_review_session({"rounds": []}, backend="fake", model="fake-reviewer", effort=None) == (None, "")


# --- 4-7. warm re-review through run_cycle -----------------------------------------------------


def test_warm_rereview_resumes_reviewer_with_incremental_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]], resume_capable: None
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        str(_write_script(tmp_path / "steps.json", _cycle_steps(second_review={
            "expect_resume": True,
            "expect_prompt_contains": ["warm re-review", "- [ ] P1: off-by-one", "+value = 2", "-value = 1", "goalpost"],
        }))),
    )
    events: list[dict[str, Any]] = []
    result = _run_cycle(JobStore(tmp_path / "state"), repo, events)
    assert result["state"] == "ready_for_final_review"
    assert [(c["role"], c["resume"]) for c in calls] == [
        ("worker", None), ("reviewer", None), ("worker", "worker-session-1"), ("reviewer", "review-session-1"),
    ]
    warm_prompt = calls[3]["prompt"]
    assert "value = 0" not in warm_prompt and "## Prior Round Blocking Findings" in warm_prompt
    assert [e["resuming"] for e in _typed(events, "review_started")] == [False, True]
    assert [e["verdict"] for e in _typed(events, "review_completed")] == ["FAIL", "PASS"]
    assert result["last_review"]["resumed"] is True and result["last_review"]["clarified"] is False
    job = JobStore(tmp_path / "state").load_job(result["job_id"])
    assert [r["kind"] for r in job["rounds"]] == ["worker", "review", "worker", "review"]
    assert job["last_review"]["report_path"] == job["rounds"][3]["response_path"]
    assert "Fix ONLY the blocking P0/P1/P2 defects" in calls[2]["prompt"]
    assert "REVIEW_SUMMARY: one blocking bug" not in calls[2]["prompt"]


def test_resume_reviewer_false_forces_cold_rereview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]], resume_capable: None
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        str(_write_script(tmp_path / "steps.json", _cycle_steps(second_review={
            "expect_resume": False, "expect_prompt_contains": ["independent read-only review", "- [ ] P1: off-by-one"],
        }))),
    )
    events: list[dict[str, Any]] = []
    result = _run_cycle(JobStore(tmp_path / "state"), repo, events, resume_reviewer=False)
    assert result["state"] == "ready_for_final_review"
    assert calls[3]["resume"] is None and "warm re-review" not in calls[3]["prompt"]
    assert [e["resuming"] for e in _typed(events, "review_started")] == [False, False]
    assert result["last_review"]["resumed"] is False


def test_unverified_adapter_never_resumes_reviewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]]
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        str(_write_script(tmp_path / "steps.json", _cycle_steps(second_review={"expect_resume": False}))),
    )
    events: list[dict[str, Any]] = []
    result = _run_cycle(JobStore(tmp_path / "state"), repo, events, resume_reviewer=True)
    assert result["state"] == "ready_for_final_review"
    assert calls[3]["role"] == "reviewer" and calls[3]["resume"] is None
    assert [e["resuming"] for e in _typed(events, "review_started")] == [False, False]
    assert result["last_review"]["resumed"] is False


def test_warm_resume_degrades_once_to_cold_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]], resume_capable: None
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    steps = _cycle_steps(second_review={})[:3] + [
        {"expect_role": "reviewer", "expect_resume": True, "raise_error": ["fake_session_mismatch", "stale session"]},
        {"expect_role": "reviewer", "expect_resume": False, "expect_prompt_contains": ["independent read-only review"],
         "response": REVIEW_PASS},
    ]
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(_write_script(tmp_path / "steps.json", steps)))
    events: list[dict[str, Any]] = []
    result = _run_cycle(JobStore(tmp_path / "state"), repo, events)
    assert result["state"] == "ready_for_final_review" and result["last_error"] is None
    reviewers = [c for c in calls if c["role"] == "reviewer"]
    assert [c["resume"] for c in reviewers] == [None, "review-session-1", None]
    assert "## Prior Round Blocking Findings" in reviewers[2]["prompt"]
    assert [e["resuming"] for e in _typed(events, "review_started")] == [False, True, False]
    assert [e["round_index"] for e in _typed(events, "review_started")] == [2, 4, 4]
    assert result["last_review"]["resumed"] is False


@pytest.mark.parametrize("code", ["effort_downgraded", "job_cancelled", "fake_tool_leak"])
def test_warm_resume_does_not_swallow_non_recoverable_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]], resume_capable: None, code: str
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    steps = _cycle_steps(second_review={})[:3] + [{"expect_role": "reviewer", "raise_error": [code, "fatal"]}]
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(_write_script(tmp_path / "steps.json", steps)))
    with pytest.raises(RelayError, match=code):
        _run_cycle(JobStore(tmp_path / "state"), repo, [])
    assert [c["resume"] for c in calls if c["role"] == "reviewer"] == [None, "review-session-1"]


# --- 8. one-turn readonly trailer clarification ------------------------------------------------


def _clarify_steps(clarify: dict[str, Any], *, review_response: str = NO_TRAILER) -> list[dict[str, Any]]:
    return [
        {"session_id": "worker-session-1", "writes": {"src/app.py": "value = 1\n"}, "response": WORKER, "credits": 1.0},
        {"session_id": "review-session-1", "expect_role": "reviewer", "response": review_response, "credits": 2.0},
        {"expect_role": "readonly", "expect_resume": True, "expect_prompt_contains": ["REVIEW_VERDICT"], "credits": 0.5,
         **clarify},
    ]


def _review(tmp_path: Path, events: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    store = JobStore(tmp_path / "state")
    jid = runner_mod.start_job(
        store, cwd=tmp_path / "repo", brief="Fix app", backend="fake", allow_globs=ALLOW, quiet=True
    )["job_id"]
    return runner_mod.review_job(store, job_id=jid, quiet=True, on_event=events.append, **extra)


def test_clarify_turn_adopts_explicit_pass_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]], resume_capable: None
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        str(_write_script(tmp_path / "steps.json", _clarify_steps(
            {"response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: verified clean"},
            review_response="No blocking issues found.\nREVIEW_SUMMARY: all good",
        ))),
    )
    events: list[dict[str, Any]] = []
    result = _review(tmp_path, events)
    assert result["state"] == "ready_for_final_review"
    assert [(c["role"], c["resume"]) for c in calls][1:] == [("reviewer", None), ("readonly", "review-session-1")]
    assert "Without re-auditing" in calls[2]["prompt"]
    job = JobStore(tmp_path / "state").load_job(result["job_id"])
    assert [r["kind"] for r in job["rounds"]] == ["worker", "review", "review_clarify"]
    assert job["rounds"][2]["round_index"] == 3 and job["rounds"][2]["role"] == "readonly"
    assert job["credits_summary"]["total_credits"] == 3.5 and job["credits_summary"]["by_model"]["fake/fake-reviewer"]["rounds"] == 2
    review = result["last_review"]
    assert review["verdict"] == "PASS" and review["inferred"] is False and review["summary"] == "verified clean"
    assert review["clarified"] is True and review["resumed"] is False
    assert review["report_path"] == job["rounds"][1]["response_path"]
    assert [(e["round_index"], e["resuming"]) for e in _typed(events, "review_started")] == [(2, False), (3, True)]
    assert [e["round_index"] for e in _typed(events, "gate_checked")] == [2, 3]
    assert _typed(events, "review_completed")[0]["verdict"] == "PASS"


def test_clarify_contradictory_pass_is_forced_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]], resume_capable: None
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        str(_write_script(tmp_path / "steps.json", _clarify_steps(
            {"response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ship it"},
            review_response="- P1: serious bug in src/app.py:3\n(forgot the trailer)",
        ))),
    )
    result = _review(tmp_path, [])
    assert result["state"] == "review_failed"
    review = result["last_review"]
    assert review["verdict"] == "FAIL" and review["inferred"] is True
    assert review["reason"] == "contradictory_clarify_pass" and "fail-closed" in review["summary"]
    assert review["clarified"] is True and review["gate_passed"] is True
    job = JobStore(tmp_path / "state").load_job(result["job_id"])
    assert job["rounds"][2]["kind"] == "review_clarify" and job["rounds"][2]["parsed"]["status"] == "PASS"
    assert review["report_path"] == job["rounds"][1]["response_path"]
    assert "P1: serious bug" in Path(review["report_path"]).read_text(encoding="utf-8")


def test_clarify_recoverable_failure_keeps_fail_closed_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]], resume_capable: None
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        str(_write_script(tmp_path / "steps.json", _clarify_steps({"raise_error": ["fake_timeout", "slow"]}))),
    )
    events: list[dict[str, Any]] = []
    failed = _review(tmp_path, events)
    assert failed["state"] == "review_failed" and failed["last_review"]["inferred"] is True
    assert failed["last_review"]["clarified"] is False and failed["last_review"]["verdict"] == "FAIL"
    assert len(calls) == 3 and len(JobStore(tmp_path / "state").load_job(failed["job_id"])["rounds"]) == 2
    assert [e["resuming"] for e in _typed(events, "review_started")] == [False, True]


def test_clarify_still_missing_trailer_keeps_fail_closed_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resume_capable: None
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        str(_write_script(tmp_path / "steps.json", _clarify_steps({"response": "Still no trailer here."}))),
    )
    result = _review(tmp_path, [])
    assert result["state"] == "review_failed" and result["last_review"]["inferred"] is True
    assert result["last_review"]["clarified"] is True
    job = JobStore(tmp_path / "state").load_job(result["job_id"])
    assert [r["kind"] for r in job["rounds"]] == ["worker", "review", "review_clarify"]
    assert job["rounds"][2]["parsed"]["inferred"] is True


def test_clarify_gate_failure_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]], resume_capable: None
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        str(_write_script(tmp_path / "steps.json", _clarify_steps({"writes": {"notes.txt": "oops\n"},
                                                                    "response": "REVIEW_VERDICT: PASS"}))),
    )
    gated = _review(tmp_path, [])
    assert gated["state"] == "gate_failed" and gated["last_review"]["gate_passed"] is False
    assert gated["last_review"]["gate_violations"] and gated["last_review"]["clarified"] is True
    assert gated["last_review"]["verdict"] == "FAIL" and len(calls) == 3


def test_explicit_verdict_never_triggers_clarify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]], resume_capable: None
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    steps = _clarify_steps({"response": "REVIEW_VERDICT: PASS"}, review_response=REVIEW_PASS)
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(_write_script(tmp_path / "steps.json", steps)))
    result = _review(tmp_path, [])
    assert result["state"] == "ready_for_final_review" and result["last_review"]["clarified"] is False
    assert len(calls) == 2


def test_unverified_adapter_skips_clarify_for_inferred_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]]
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        str(_write_script(tmp_path / "steps.json", _clarify_steps({"expect_role": "readonly", "response": REVIEW_PASS}))),
    )
    result = _review(tmp_path, [])
    assert result["state"] == "review_failed" and result["last_review"]["inferred"] is True
    assert result["last_review"]["clarified"] is False and len(calls) == 2


# --- 9. gate_details on gate_failed payloads ----------------------------------------------------


def _job(**overrides: Any) -> dict[str, Any]:
    return {
        "job_id": "job-gate", "state": "gate_failed", "cwd": "/repo", "role": "worker", "backend": "fake",
        "model": "m", "effort": "high", "rounds": [], "touched_files": ["docs/b.md", "src/secret.py", "src/a.py"],
        "allow_globs": ["src/**"], "deny_globs": ["src/secret.py"], **overrides,
    }


def test_gate_details_partitions_touched_files() -> None:
    payload = _compact_payload(_job())
    assert payload["gate_details"] == {"in_scope_files": ["src/a.py"], "out_of_scope_files": ["docs/b.md", "src/secret.py"]}
    assert "gate_details" not in _compact_payload(_job(state="awaiting_review"))
    assert "gate_details" not in _compact_payload(_job(allow_globs=[]))
    assert "gate_details" not in _compact_payload(_job(role="readonly"))
    assert _compact_payload(_job(deny_globs=[]))["gate_details"] == {
        "in_scope_files": ["src/a.py", "src/secret.py"], "out_of_scope_files": ["docs/b.md"]
    }
    assert _compact_payload(_job(touched_files=None))["gate_details"] == {"in_scope_files": [], "out_of_scope_files": []}
