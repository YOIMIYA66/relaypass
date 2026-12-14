"""Unit tests for the external reviewer bridge and decision-context packet primitives."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from relaypass.core import RelayError, utc_now
from relaypass.hub_review import (
    apply_external_review_to_job,
    build_decision_context_packet,
    build_external_rework_prompt,
    normalize_external_review,
)
from relaypass.store import JobStore

# Synthetic tokens assembled at runtime so static secret scanners never flag this file.
_AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"
_GITHUB_TOKEN = "ghp_" + "A" * 36


def _store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "state")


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


def _read_events(store: JobStore, job_id: str) -> list[dict[str, Any]]:
    path = store.job_dir(job_id) / "events.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _init_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.autocrlf", "false")
    return repo


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _commit_all(repo: Path, message: str = "commit") -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


# ---------------------------------------------------------------------------
# normalize_external_review
# ---------------------------------------------------------------------------


def test_normalize_clean_pass_strips_fields_and_returns_structured_dict() -> None:
    review = normalize_external_review(
        verdict=" pass ",
        summary="  Looks safe to ship.  ",
        must_preserve=[" Keep API stable ", "Keep API stable", "", "  "],
    )

    assert review == {
        "verdict": "PASS",
        "summary": "Looks safe to ship.",
        "findings": [],
        "blocking_findings": [],
        "advisory_findings": [],
        "must_preserve": ["Keep API stable"],
        "body": "",
    }


def test_normalize_pass_with_p3_and_low_advisory_only_is_allowed() -> None:
    review = normalize_external_review(
        verdict="PASS",
        summary="Approved with nits.",
        findings=["- P3: rename local helper", "LOW: add a docstring"],
        body="## Findings\n- P3: rename local helper\n- LOW: tidy imports\n",
    )

    assert review["verdict"] == "PASS"
    assert review["blocking_findings"] == []
    assert review["findings"] == [
        "- P3: rename local helper",
        "LOW: add a docstring",
        "- LOW: tidy imports",
    ]
    assert review["advisory_findings"] == review["findings"]


@pytest.mark.parametrize(
    "finding",
    [
        "P0: auth bypass",
        "P1: missing bounds check",
        "P2: timeout race",
        "BLOCKER: data loss",
        "HIGH: crash on empty input",
        "MEDIUM: retry leak",
    ],
)
def test_normalize_pass_with_blocking_finding_is_rejected_fail_closed(finding: str) -> None:
    with pytest.raises(RelayError) as excinfo:
        normalize_external_review(verdict="PASS", summary="Looks fine.", findings=[finding])

    assert excinfo.value.code == "contradictory_review_verdict"
    assert "blocking findings (P0/P1/P2)" in excinfo.value.message


def test_normalize_pass_with_blocking_finding_from_body_is_rejected() -> None:
    with pytest.raises(RelayError) as excinfo:
        normalize_external_review(
            verdict="PASS",
            summary="No explicit issues.",
            body="## Findings\n- P2: unhandled timeout path\n",
        )

    assert excinfo.value.code == "contradictory_review_verdict"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"verdict": "CHANGES_REQUESTED"},
        {"verdict": "CHANGES_REQUESTED", "summary": "   ", "findings": ["  ", ""], "body": "\n\t"},
    ],
)
def test_normalize_changes_requested_without_content_is_rejected(kwargs: dict[str, Any]) -> None:
    with pytest.raises(RelayError) as excinfo:
        normalize_external_review(**kwargs)

    assert excinfo.value.code == "invalid_args"
    assert "requires a summary, findings, or review body" in excinfo.value.message


def test_normalize_changes_requested_accepts_summary_only() -> None:
    review = normalize_external_review(verdict="changes_requested", summary="Fix the race condition.")

    assert review["verdict"] == "CHANGES_REQUESTED"
    assert review["summary"] == "Fix the race condition."
    assert review["findings"] == []


def test_normalize_merges_explicit_and_body_findings_with_order_and_deduplication() -> None:
    review = normalize_external_review(
        verdict="CHANGES_REQUESTED",
        summary="Please address these.",
        findings=["- P1: null check missing", "  - P3: naming nit  "],
        body="## Findings\n- P1: null check missing\n- P2: timeout race\n\nExtra narrative.\n",
    )

    assert review["findings"] == [
        "- P1: null check missing",
        "- P3: naming nit",
        "- P2: timeout race",
    ]
    assert review["blocking_findings"] == [
        "- P1: null check missing",
        "- P2: timeout race",
    ]
    assert review["advisory_findings"] == ["- P3: naming nit"]
    assert review["body"].startswith("## Findings")


def test_normalize_ignores_fenced_code_block_spoofed_findings() -> None:
    body = (
        "Reviewer note.\n\n"
        "```markdown\n"
        "## Findings\n"
        "- P0: spoofed blocking finding inside fence\n"
        "```\n\n"
        "- P3: real advisory outside fence\n"
    )

    review = normalize_external_review(verdict="PASS", summary="Fine.", body=body)

    assert review["verdict"] == "PASS"
    assert review["blocking_findings"] == []
    assert review["findings"] == ["- P3: real advisory outside fence"]


def test_normalize_rejects_unknown_verdicts_and_invalid_types() -> None:
    for verdict in ("FAIL", "DONE", ""):
        with pytest.raises(RelayError) as excinfo:
            normalize_external_review(verdict=verdict)
        assert excinfo.value.code == "invalid_args"

    with pytest.raises(RelayError) as excinfo:
        normalize_external_review(verdict="PASS", findings="P1: not a list")  # type: ignore[arg-type]
    assert excinfo.value.code == "invalid_args"

    with pytest.raises(RelayError) as excinfo:
        normalize_external_review(verdict="PASS", summary=None)  # type: ignore[arg-type]
    assert excinfo.value.code == "invalid_args"


# ---------------------------------------------------------------------------
# apply_external_review_to_job
# ---------------------------------------------------------------------------


def test_apply_pass_updates_job_state_and_audit_trail(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _create_job(store)
    review = normalize_external_review(
        verdict="PASS",
        summary="Looks good.",
        findings=["P3: optional rename"],
        must_preserve=["Keep public schema stable"],
    )

    result = apply_external_review_to_job(
        store,
        job_id=job_id,
        review=review,
        reviewer="  external-bot  ",
        review_id="rev-1",
    )

    assert result["job_id"] == job_id
    assert result["job_state"] == "ready_for_final_review"
    last_review = result["last_review"]
    assert last_review["verdict"] == "PASS"
    assert last_review["summary"] == "Looks good."
    assert last_review["findings"] == ["P3: optional rename"]
    assert last_review["blocking_findings"] == []
    assert last_review["advisory_findings"] == ["P3: optional rename"]
    assert last_review["must_preserve"] == ["Keep public schema stable"]
    assert last_review["reviewer"] == "external-bot"
    assert last_review["source"] == "external"
    assert last_review["review_id"] == "rev-1"
    assert last_review["reviewed_at"]

    reloaded = store.load_job(job_id)
    assert reloaded["state"] == "ready_for_final_review"
    assert reloaded["last_review"] == last_review
    assert reloaded["external_reviews"] == [last_review]
    assert reloaded["updated_at"]

    events = _read_events(store, job_id)
    assert len(events) == 1
    event = events[0]
    assert event["event"] == "external_review_recorded"
    assert event["job_id"] == job_id
    assert event["verdict"] == "PASS"
    assert event["reviewer"] == "external-bot"
    assert event["review_id"] == "rev-1"
    assert event["blocking_count"] == 0
    assert event["ts"]


def test_apply_changes_requested_sets_state_and_records_blocking_count(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _create_job(store, state="awaiting_review")
    review = normalize_external_review(
        verdict="CHANGES_REQUESTED",
        summary="Fix the blocking bug.",
        findings=["P1: missing null check", "P3: rename helper"],
    )

    result = apply_external_review_to_job(
        store,
        job_id=job_id,
        review=review,
        reviewer="external-reviewer",
        review_id="rev-2",
    )

    assert result["job_state"] == "changes_requested"
    assert result["last_review"]["blocking_findings"] == ["P1: missing null check"]
    assert result["last_review"]["advisory_findings"] == ["P3: rename helper"]
    reloaded = store.load_job(job_id)
    assert reloaded["state"] == "changes_requested"
    assert reloaded["last_review"]["verdict"] == "CHANGES_REQUESTED"

    events = _read_events(store, job_id)
    assert events[-1]["event"] == "external_review_recorded"
    assert events[-1]["verdict"] == "CHANGES_REQUESTED"
    assert events[-1]["blocking_count"] == 1


def test_apply_appends_external_reviews_and_events_across_reviews(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _create_job(store)
    changes = normalize_external_review(
        verdict="CHANGES_REQUESTED", summary="Fix it.", findings=["P1: bug"]
    )
    approved = normalize_external_review(verdict="PASS", summary="Fixed.")

    apply_external_review_to_job(store, job_id=job_id, review=changes, reviewer="ext", review_id="rev-a")
    result = apply_external_review_to_job(
        store, job_id=job_id, review=approved, reviewer="ext", review_id="rev-b"
    )

    reloaded = store.load_job(job_id)
    assert result["job_state"] == "ready_for_final_review"
    assert [item["review_id"] for item in reloaded["external_reviews"]] == ["rev-a", "rev-b"]
    assert [item["verdict"] for item in reloaded["external_reviews"]] == ["CHANGES_REQUESTED", "PASS"]
    assert [event["review_id"] for event in _read_events(store, job_id)] == ["rev-a", "rev-b"]


@pytest.mark.parametrize("state", ["accepted", "reverted", "cancelled"])
def test_apply_rejects_terminal_job_states(tmp_path: Path, state: str) -> None:
    store = _store(tmp_path)
    job_id = _create_job(store, state=state)
    review = normalize_external_review(verdict="PASS", summary="Looks good.")

    with pytest.raises(RelayError) as excinfo:
        apply_external_review_to_job(store, job_id=job_id, review=review, reviewer="external")

    assert excinfo.value.code == "job_terminal"
    assert store.load_job(job_id)["state"] == state
    assert not (store.job_dir(job_id) / "events.jsonl").exists()


def test_apply_rejects_running_job_and_missing_job_and_bad_reviewer(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _create_job(store, state="running")
    review = normalize_external_review(verdict="PASS", summary="Looks good.")

    with pytest.raises(RelayError) as excinfo:
        apply_external_review_to_job(store, job_id=job_id, review=review, reviewer="external")
    assert excinfo.value.code == "job_running"
    assert excinfo.value.message == "Cannot record external review while job is still running"
    assert store.load_job(job_id)["state"] == "running"

    with pytest.raises(RelayError) as excinfo:
        apply_external_review_to_job(store, job_id="missing-job", review=review, reviewer="external")
    assert excinfo.value.code == "job_not_found"

    with pytest.raises(RelayError) as excinfo:
        apply_external_review_to_job(store, job_id=job_id, review=review, reviewer="   ")
    assert excinfo.value.code == "invalid_args"


def test_apply_rejects_contradictory_un_normalized_pass_review(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _create_job(store)
    bad_review = {
        "verdict": "PASS",
        "summary": "Contradictory.",
        "findings": ["P1: bug"],
        "blocking_findings": ["P1: bug"],
    }

    with pytest.raises(RelayError) as excinfo:
        apply_external_review_to_job(store, job_id=job_id, review=bad_review, reviewer="external")

    assert excinfo.value.code == "contradictory_review_verdict"
    assert store.load_job(job_id)["state"] == "awaiting_review"


# ---------------------------------------------------------------------------
# build_external_rework_prompt
# ---------------------------------------------------------------------------


def test_build_external_rework_prompt_drops_advisories_and_keeps_blocking_and_unlabeled() -> None:
    prompt = build_external_rework_prompt(
        blocking_findings=[
            "P0: fix auth bypass",
            "P1: validate input",
            "P2: handle timeout",
            "BLOCKER: checkout race",
            "HIGH: memory leak",
            "MEDIUM: retry storm",
            "P3: rename helper",
            "LOW: add a comment",
            "- **P3**: style nit",
            "[LOW] typo in docs",
            "LOW - minor cleanup",
            "Add a regression test for empty input",
        ],
        summary="Auth path needs fixes.",
        must_preserve=["Keep public API stable", "Do not modify the job schema", "Keep public API stable"],
        reviewer="ext-reviewer",
    )

    for kept in (
        "P0: fix auth bypass",
        "P1: validate input",
        "P2: handle timeout",
        "BLOCKER: checkout race",
        "HIGH: memory leak",
        "MEDIUM: retry storm",
        "Add a regression test for empty input",
        "Auth path needs fixes.",
        "ext-reviewer",
    ):
        assert kept in prompt
    for dropped in (
        "P3: rename helper",
        "LOW: add a comment",
        "**P3**: style nit",
        "[LOW] typo in docs",
        "LOW - minor cleanup",
    ):
        assert dropped not in prompt
    assert (
        "Fix ONLY the blocking defects above; do NOT spend turns refactoring or addressing non-blocking "
        "P3/LOW advisory suggestions."
    ) in prompt
    assert "Anti-Goalpost-Shifting" in prompt
    assert "## Must-Preserve Invariants" in prompt
    assert prompt.count("Keep public API stable") == 1
    assert "Do not modify the job schema" in prompt


def test_build_external_rework_prompt_omits_must_preserve_section_when_empty() -> None:
    prompt = build_external_rework_prompt(blocking_findings=["P1: fix bug"])

    assert "P1: fix bug" in prompt
    assert "## Must-Preserve Invariants" not in prompt
    assert "non-blocking P3/LOW advisory suggestions." in prompt


# ---------------------------------------------------------------------------
# build_decision_context_packet
# ---------------------------------------------------------------------------


def test_build_decision_context_packet_reads_job_summary_patch_and_redacts(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _create_job(
        store,
        state="changes_requested",
        backend="codex",
        rounds=[{"round_index": 1}, {"round_index": 2}],
        last_verify={"passed": True, "commands_count": 1},
        last_review={"verdict": "CHANGES_REQUESTED", "summary": "Fix timeout path"},
        gate_details={"in_scope_files": ["relaypass/app.py"], "out_of_scope_files": []},
    )
    _write(
        store.job_dir(job_id) / "changes.patch",
        "diff --git a/app.py b/app.py\n+aws=" + _AWS_KEY + "\n",
    )

    result = build_decision_context_packet(
        store,
        job_id=job_id,
        extra_context="External note token=" + _GITHUB_TOKEN,
    )

    packet = result["context_packet"]
    diff_excerpt = result["diff_excerpt"]
    assert job_id in packet
    assert "changes_requested" in packet
    assert "codex" in packet
    assert '"rounds_count": 2' in packet
    assert "Fix timeout path" in packet
    assert "relaypass/app.py" in packet
    assert "[REDACTED:github_token]" in packet
    assert _GITHUB_TOKEN not in packet
    assert "diff --git a/app.py b/app.py" in diff_excerpt
    assert "[REDACTED:aws_access_key]" in diff_excerpt
    assert _AWS_KEY not in diff_excerpt
    assert result["redactions_count"] == 2
    assert result["redacted_rules"] == ["aws_access_key", "github_token"]
    assert result["context_truncated"] is False
    assert result["diff_truncated"] is False
    assert result["context_bytes"] == len(packet.encode("utf-8"))
    assert result["diff_bytes"] == len(diff_excerpt.encode("utf-8"))


def test_build_decision_context_packet_enforces_utf8_byte_caps_without_splitting_chars(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    job_id = _create_job(store)
    _write(store.job_dir(job_id) / "changes.patch", "é" * 400)

    result = build_decision_context_packet(
        store,
        job_id=job_id,
        extra_context="é" * 400,
        max_packet_bytes=64,
        max_diff_bytes=50,
    )

    assert result["context_bytes"] <= 64
    assert result["context_bytes"] == len(result["context_packet"].encode("utf-8"))
    assert result["context_truncated"] is True
    assert result["diff_bytes"] <= 50
    assert result["diff_bytes"] == len(result["diff_excerpt"].encode("utf-8"))
    assert result["diff_truncated"] is True
    assert "\ufffd" not in result["context_packet"]
    assert "\ufffd" not in result["diff_excerpt"]


def test_build_decision_context_packet_multibyte_boundary_is_clean(tmp_path: Path) -> None:
    store = _store(tmp_path)
    result = build_decision_context_packet(
        store,
        extra_context="é" * 10,
        max_packet_bytes=21,
        max_diff_bytes=1,
    )

    assert result["context_packet"] == "## Extra Context\n\né"
    assert result["context_bytes"] == 20
    assert result["context_truncated"] is True
    assert result["diff_excerpt"] == ""
    assert result["diff_bytes"] == 0
    assert result["diff_truncated"] is False


def test_build_decision_context_packet_rejects_out_of_range_caps(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _create_job(store)

    for kwargs in (
        {"max_packet_bytes": 0},
        {"max_packet_bytes": 51_201},
        {"max_packet_bytes": True},
        {"max_diff_bytes": 0},
        {"max_diff_bytes": 32_769},
    ):
        with pytest.raises(RelayError) as excinfo:
            build_decision_context_packet(store, job_id=job_id, **kwargs)  # type: ignore[arg-type]
        assert excinfo.value.code == "invalid_args"


def test_build_decision_context_packet_missing_patch_returns_empty_diff(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _create_job(store)

    result = build_decision_context_packet(store, job_id=job_id)

    assert "## Job Context" in result["context_packet"]
    assert result["diff_excerpt"] == ""
    assert result["diff_bytes"] == 0
    assert result["diff_truncated"] is False
    assert result["redactions_count"] == 0
    assert result["redacted_rules"] == []


def test_build_decision_context_packet_cwd_temp_git_repo(tmp_path: Path) -> None:
    store = _store(tmp_path)
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "tracked.txt", "hello\n")
    _commit_all(repo)
    _write(repo / "tracked.txt", "hello\nworld\ntoken=" + _GITHUB_TOKEN + "\n")
    _write(repo / "untracked.txt", "loose\n")

    result = build_decision_context_packet(
        store,
        cwd=repo,
        extra_context="Focus on the timeout path.",
    )

    packet = result["context_packet"]
    diff_excerpt = result["diff_excerpt"]
    assert "## Repository Status" in packet
    assert "tracked.txt" in packet
    assert "untracked.txt" in packet
    assert "Focus on the timeout path." in packet
    assert "diff --git a/tracked.txt b/tracked.txt" in diff_excerpt
    assert "world" in diff_excerpt
    assert "[REDACTED:github_token]" in diff_excerpt
    assert _GITHUB_TOKEN not in diff_excerpt
    assert result["redactions_count"] == 1
    assert result["redacted_rules"] == ["github_token"]
    assert result["diff_truncated"] is False
