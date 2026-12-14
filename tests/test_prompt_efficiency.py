"""Offline tests for prompt-efficiency contracts and blocking-findings primitives."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from relaypass import runner as runner_mod
from relaypass.core import (
    build_prior_review_block,
    build_rereview_prompt,
    build_reviewer_prompt,
    build_worker_prompt,
    extract_blocking_findings,
    extract_findings,
)
from relaypass.store import JobStore


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "runs").mkdir(exist_ok=True)
    (repo / "runs" / "test_access.log").write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)


def _round_prompt(state: Path, job_id: str, round_index: int) -> str:
    return (state / "jobs" / job_id / "rounds" / f"round_{round_index:02d}" / "prompt.md").read_text(encoding="utf-8")


def test_extract_findings_keeps_severity_bullets_and_ignores_fences():
    text = (
        "- P0 critical bug\n"
        "* **P1** serious bug\n"
        "- [P2] medium bug\n"
        "- P3 nit\n"
        "- LOW typo\n"
        "- BLOCKER deadlock\n"
        "- HIGH risk\n"
        "- MEDIUM concern\n"
        "```text\n"
        "- P0 fenced spoof\n"
        "```\n"
        "~~~\n"
        "- P1 tilde spoof\n"
        "~~~\n"
        "Not a finding, just prose about P1.\n"
    )
    findings = extract_findings(text)
    assert findings == [
        "- P0 critical bug",
        "* **P1** serious bug",
        "- [P2] medium bug",
        "- P3 nit",
        "- LOW typo",
        "- BLOCKER deadlock",
        "- HIGH risk",
        "- MEDIUM concern",
    ]
    assert not any("spoof" in item for item in findings)


def test_extract_findings_is_case_insensitive():
    findings = extract_findings("- p1 lower\n* blocker lower\n- high lower\n")
    assert findings == ["- p1 lower", "* blocker lower", "- high lower"]


def test_extract_blocking_findings_excludes_p3_and_low_and_fenced():
    text = (
        "- P0 critical\n"
        "- P1 serious\n"
        "- P2 medium\n"
        "- P3 nit\n"
        "- BLOCKER deadlock\n"
        "- HIGH risk\n"
        "- MEDIUM concern\n"
        "- LOW typo\n"
        "```\n- P0 fenced spoof\n```\n"
        "~~~\n- BLOCKER tilde spoof\n~~~\n"
    )
    assert extract_blocking_findings(text) == [
        "- P0 critical",
        "- P1 serious",
        "- P2 medium",
        "- BLOCKER deadlock",
        "- HIGH risk",
        "- MEDIUM concern",
    ]


def test_extract_blocking_findings_accepts_pre_extracted_list():
    findings = ["- P1 bug", "- P3 nit", "* **MEDIUM** risk", "- LOW tweak", "- [P2] edge"]
    assert extract_blocking_findings(findings) == ["- P1 bug", "* **MEDIUM** risk", "- [P2] edge"]


def test_extract_blocking_findings_no_false_positive_on_bare_prose():
    assert extract_blocking_findings("The module has a P10 constant.\nP1 is discussed inline.") == []


def test_extract_findings_scopes_to_explicit_findings_section():
    text = (
        "All files inspected. Verification summary:\n\n"
        "- **P0 commit ordering**: verified exact match.\n"
        "- **P1 user-DNS preservation**: verified.\n"
        "- **P1 pending-record retention**: verified.\n\n"
        "## Findings\n"
        "- **P3 — Minor note**: src/app.py:42 advisory only.\n\n"
        "REVIEW_VERDICT: PASS\n"
    )
    assert extract_findings(text) == ["- **P3 — Minor note**: src/app.py:42 advisory only."]
    assert extract_blocking_findings(text) == []


def test_extract_findings_empty_findings_section_ignores_summary_checklist():
    text = (
        "## Verification Summary\n"
        "- **P0 fix**: confirmed.\n"
        "- **P1 regression test**: confirmed.\n\n"
        "## Findings\n"
        "- None\n"
    )
    assert extract_findings(text) == []
    assert extract_blocking_findings(text) == []


def test_extract_findings_keeps_subsections_and_stops_at_sibling_heading():
    text = (
        "## Review Findings\n"
        "### Blocking Findings\n"
        "- **P1 — Unchecked error**: src/app.py:10\n"
        "### Advisory Notes\n"
        "- **P3 — Style nit**: src/app.py:20\n"
        "## Verification\n"
        "- **P0 original bug**: verified fixed.\n"
    )
    assert extract_findings(text) == [
        "- **P1 — Unchecked error**: src/app.py:10",
        "- **P3 — Style nit**: src/app.py:20",
    ]
    assert extract_blocking_findings(text) == ["- **P1 — Unchecked error**: src/app.py:10"]


def test_extract_findings_ignores_fenced_findings_heading():
    text = (
        "```markdown\n"
        "## Findings\n"
        "- None\n"
        "```\n"
        "- **P1 — Real defect**: src/app.py:7\n"
    )
    assert extract_findings(text) == ["- **P1 — Real defect**: src/app.py:7"]
    assert extract_blocking_findings(text) == ["- **P1 — Real defect**: src/app.py:7"]


def test_build_prior_review_block_embeds_checklist_diff_and_contract():
    block = build_prior_review_block(
        ["- P1 broken guard", "* **P2** flaky test"],
        fix_summary="Tightened the guard and de-flaked the test.",
        fix_diff="```diff\n- old\n+ new\n```",
        verify_summary="pytest: 42 passed",
    )
    assert "- [ ] P1 broken guard" in block
    assert "- [ ] **P2** flaky test" in block
    assert "## Latest Fix Summary" in block
    assert "Tightened the guard and de-flaked the test." in block
    assert "## Updated Local Verification" in block
    assert "pytest: 42 passed" in block
    assert "## Anti-Goalpost-Shifting Rule" in block
    assert "REVIEW_VERDICT: PASS" in block
    # Embedded triple backticks in the diff force a longer outer fence.
    assert "````diff" in block
    assert block.count("````diff") == 1


def test_build_prior_review_block_handles_empty_findings():
    block = build_prior_review_block([])
    assert "(no prior blocking findings recorded)" in block
    assert "## Anti-Goalpost-Shifting Rule" in block


def test_build_rereview_prompt_restates_rules_and_canonical_trailer():
    prompt = build_rereview_prompt(
        ["- P1 broken guard"],
        fix_summary="fixed",
        fix_diff="+ new guard",
        verify_summary="ok",
        deny_globs=["secrets/**"],
        round_index=3,
    )
    assert "warm re-review round 3" in prompt
    assert "Strictly forbidden paths (do not read): secrets/**" in prompt
    assert "- [ ] P1 broken guard" in prompt
    assert "## Anti-Goalpost-Shifting Rule" in prompt
    assert "REVIEW_VERDICT: PASS | FAIL | NEED_INPUT | BLOCKED" in prompt
    assert "REVIEW_SUMMARY: <concise 1-3 line verdict summary>" in prompt
    assert "RELAY_QUESTION: <required only if NEED_INPUT>" in prompt
    assert "RELAY_REASON: <required only if BLOCKED>" in prompt
    assert "CHANGES_REQUESTED" not in prompt


def test_build_worker_prompt_start_round_injects_verification_and_preflight():
    prompt = build_worker_prompt(
        "brief",
        allow_globs=["src/**"],
        deny_globs=[],
        forbid_commit=True,
        audit_logs=[],
        round_index=1,
        verify_cmds=["python -m pytest -q", "ruff check ."],
    )
    assert "## Local Verification Commands (Run Before Finishing)" in prompt
    assert "- `python -m pytest -q`" in prompt
    assert "- `ruff check .`" in prompt
    assert "Fail fast" in prompt
    assert "Clean workspace hygiene" in prompt
    assert "RELAY_STATUS: DONE | NEED_INPUT | BLOCKED" in prompt


@pytest.mark.parametrize("verify_cmds", [None, []])
def test_build_worker_prompt_start_round_omits_verification_when_empty(verify_cmds):
    prompt = build_worker_prompt(
        "brief",
        allow_globs=["src/**"],
        deny_globs=[],
        forbid_commit=True,
        audit_logs=[],
        round_index=1,
        verify_cmds=verify_cmds,
    )
    assert "## Local Verification Commands (Run Before Finishing)" not in prompt


def test_build_worker_prompt_reply_restates_scope_and_verification():
    prompt = build_worker_prompt(
        "please fix",
        allow_globs=["src/**"],
        deny_globs=["secrets/**"],
        forbid_commit=True,
        audit_logs=["runs/test_access.log"],
        round_index=2,
        is_reply=True,
        verify_cmds=["python -m pytest -q"],
    )
    assert "## Restated Execution Rules" in prompt
    assert "src/**" in prompt
    assert "secrets/**" in prompt
    assert "runs/test_access.log" in prompt
    assert "Do NOT run `git commit`" in prompt
    assert "Do NOT run `git push`" in prompt
    assert "## Local Verification Commands (Run Before Finishing)" in prompt
    assert "- `python -m pytest -q`" in prompt
    assert "RELAY_STATUS: DONE | NEED_INPUT | BLOCKED" in prompt
    assert "RELAY_REASON: <required only if BLOCKED>" in prompt


def test_build_worker_prompt_reply_always_forbids_push_even_without_scope():
    prompt = build_worker_prompt(
        "please fix",
        allow_globs=[],
        deny_globs=[],
        forbid_commit=False,
        audit_logs=[],
        round_index=2,
        is_reply=True,
    )
    assert "Do NOT run `git push`" in prompt
    assert "Do NOT run `git commit`" not in prompt


def test_build_reviewer_prompt_embeds_prior_block_only_when_present():
    block = build_prior_review_block(["- P1 broken guard"], fix_summary="fixed")
    common = dict(
        brief="b",
        worker_report="report",
        changed_files=["src/calc.py"],
        diff_excerpt="+ x",
        verify_cmds=["pytest -q"],
        deny_globs=[],
        round_index=2,
    )
    clean = build_reviewer_prompt(**common)
    empty = build_reviewer_prompt(**common, prior_review_block="")
    embedded = build_reviewer_prompt(**common, prior_review_block=block)

    assert "Anti-Goalpost-Shifting Rule" not in clean
    assert clean == empty
    assert "## Anti-Goalpost-Shifting Rule" in embedded
    assert "- [ ] P1 broken guard" in embedded
    assert "REVIEW_VERDICT: PASS | FAIL | NEED_INPUT | BLOCKED" in embedded


def test_start_and_reply_rounds_persist_verify_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps(
            {
                "session_id": "sess-pe",
                "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: ok",
            }
        ),
    )
    store = JobStore(state)
    jid = runner_mod.start_job(
        store,
        cwd=repo,
        brief="Fix add()",
        backend="fake",
        job_id="pe-start-reply",
        allow_globs=["src/calc.py"],
        deny_globs=["secrets/**"],
        audit_logs=["runs/test_access.log"],
        verify_cmds=["python -m pytest -q"],
        quiet=True,
    )["job_id"]

    start_prompt = _round_prompt(state, jid, 1)
    assert "## Local Verification Commands (Run Before Finishing)" in start_prompt
    assert "- `python -m pytest -q`" in start_prompt
    assert "Fail fast" in start_prompt
    assert "Clean workspace hygiene" in start_prompt

    runner_mod.reply_job(store, job_id=jid, message="continue", quiet=True)
    reply_prompt = _round_prompt(state, jid, 2)
    assert "## Restated Execution Rules" in reply_prompt
    assert "src/calc.py" in reply_prompt
    assert "secrets/**" in reply_prompt
    assert "runs/test_access.log" in reply_prompt
    assert "Do NOT run `git commit`" in reply_prompt
    assert "## Local Verification Commands (Run Before Finishing)" in reply_prompt
    assert "- `python -m pytest -q`" in reply_prompt


def test_readonly_start_round_omits_verify_cmds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    monkeypatch.setenv(
        "RELAYPASS_FAKE_SCRIPT",
        json.dumps({"session_id": "sess-ro", "response": "Audited.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: ok"}),
    )
    store = JobStore(state)
    jid = runner_mod.start_job(
        store,
        cwd=repo,
        brief="Audit only",
        backend="fake",
        role="readonly",
        job_id="pe-readonly",
        verify_cmds=["python -m pytest -q"],
        quiet=True,
    )["job_id"]

    prompt = _round_prompt(state, jid, 1)
    assert "## Local Verification Commands (Run Before Finishing)" not in prompt
    assert "python -m pytest -q" not in prompt
