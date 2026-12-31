from __future__ import annotations

from typing import Any

from relaypass.hub_workbench import (
    SNAPSHOT_SCHEMA_VERSION,
    build_decision_review_prompt,
    build_handoff_prompt,
    normalize_workbench_snapshot,
    render_workbench_html,
)


def _full_snapshot() -> dict[str, Any]:
    return {
        "generated_at": "2026-01-02T03:04:05+00:00",
        "pending_decisions": [
            {
                "decision_id": "dec-123",
                "thread_id": "thr-456",
                "job_id": "job-111",
                "status": "waiting_decision",
                "question": "Choose rollout strategy?",
                "options": ["Canary", "Full"],
                "context_packet": "context payload",
                "diff_excerpt": "+ added line",
                "requested_by": "planner",
                "created_at": "2026-01-02T03:00:00+00:00",
            }
        ],
        "pending_approvals": [
            {
                "approval_id": "apr-789",
                "thread_id": "thr-456",
                "job_id": "job-111",
                "action": "Apply patch to main",
                "status": "waiting_approval",
                "summary": "Touches one module",
                "requested_by": "executor",
                "created_at": "2026-01-02T03:01:00+00:00",
            }
        ],
        "threads": [
            {
                "thread_id": "thr-456",
                "title": "Release prep",
                "goal": "Ship v1.9.0",
                "cwd": "/workspace/app",
                "collab_state": "waiting_decision",
                "job_id": "job-111",
                "exec_state": "running",
                "must_preserve": ["public API", "audit log"],
                "messages_count": 12,
                "updated_at": "2026-01-02T03:02:00+00:00",
            }
        ],
        "external_reviews": [
            {
                "review_id": "rev-1",
                "thread_id": "thr-456",
                "job_id": "job-111",
                "verdict": "changes_requested",
                "reviewer": "reviewer-bot",
                "summary": "Please fix blocking issues",
                "blocking_findings": ["P1: missing guard"],
                "findings": ["P3: naming nit"],
                "created_at": "2026-01-02T03:03:00+00:00",
            }
        ],
        "jobs": [
            {
                "job_id": "job-111",
                "state": "running",
                "backend": "mock-backend",
                "rounds_count": 2,
                "updated_at": "2026-01-02T03:02:30+00:00",
                "diff_excerpt": "diff --git a/x b/x",
                "gate_passed": True,
                "gate_details": "scope ok; secrets clean",
            }
        ],
    }


def test_normalize_empty_snapshot() -> None:
    data = normalize_workbench_snapshot({})
    assert data["schema_version"] == SNAPSHOT_SCHEMA_VERSION == "1.9-readonly-v1"
    assert isinstance(data["generated_at"], str) and data["generated_at"]
    assert data["summary"] == {
        "threads_total": 0,
        "pending_decisions": 0,
        "pending_approvals": 0,
        "external_reviews": 0,
        "active_reservations": 0,
        "jobs_total": 0,
    }
    for key in ("pending_decisions", "pending_approvals", "threads", "external_reviews", "jobs"):
        assert data[key] == []


def test_normalize_partial_snapshot_tolerates_missing_and_none() -> None:
    raw: dict[str, Any] = {
        "generated_at": None,
        "pending_decisions": [{"decision_id": "d1", "options": None, "thread_id": None}, "ignored-fields"],
        "pending_approvals": None,
        "threads": [{"thread_id": "t1", "collab_state": "WAITING_DECISION", "job_id": "j1", "must_preserve": None}],
        "external_reviews": [{"review_id": "r1", "job_id": None}],
        "jobs": [{"job_id": "j1", "state": "RUNNING", "gate_passed": "true", "rounds_count": "3"}],
        "summary": {"pending_decisions": 9, "active_reservations": 4},
    }
    data = normalize_workbench_snapshot(raw)
    assert data["generated_at"]
    decision = data["pending_decisions"][0]
    assert decision["decision_id"] == "d1"
    assert decision["options"] == []
    assert decision["thread_id"] == ""
    assert decision["status"] == "pending"
    thread = data["threads"][0]
    assert thread["collab_state"] == "waiting_decision"
    assert thread["exec_state"] == "running"
    assert thread["must_preserve"] == []
    review = data["external_reviews"][0]
    assert review["verdict"] == ""
    assert review["job_id"] == ""
    job = data["jobs"][0]
    assert job["state"] == "running"
    assert job["gate_passed"] is True
    assert job["rounds_count"] == 3
    assert data["summary"]["pending_decisions"] == 9
    assert data["summary"]["pending_approvals"] == 0
    assert data["summary"]["threads_total"] == 1
    assert data["summary"]["external_reviews"] == 1
    assert data["summary"]["jobs_total"] == 1
    assert data["summary"]["active_reservations"] == 4


def test_normalize_full_snapshot() -> None:
    data = normalize_workbench_snapshot(_full_snapshot())
    assert data["generated_at"] == "2026-01-02T03:04:05+00:00"
    assert data["summary"] == {
        "threads_total": 1,
        "pending_decisions": 1,
        "pending_approvals": 1,
        "external_reviews": 1,
        "active_reservations": 0,
        "jobs_total": 1,
    }
    decision = data["pending_decisions"][0]
    assert decision == {
        "decision_id": "dec-123",
        "thread_id": "thr-456",
        "job_id": "job-111",
        "status": "waiting_decision",
        "question": "Choose rollout strategy?",
        "options": ["Canary", "Full"],
        "context_packet": "context payload",
        "diff_excerpt": "+ added line",
        "requested_by": "planner",
        "created_at": "2026-01-02T03:00:00+00:00",
    }
    approval = data["pending_approvals"][0]
    assert approval["approval_id"] == "apr-789"
    assert approval["action"] == "Apply patch to main"
    assert approval["status"] == "waiting_approval"
    thread = data["threads"][0]
    assert thread["must_preserve"] == ["public API", "audit log"]
    assert thread["messages_count"] == 12
    review = data["external_reviews"][0]
    assert review["verdict"] == "CHANGES_REQUESTED"
    assert review["blocking_findings"] == ["P1: missing guard"]
    assert review["findings"] == ["P3: naming nit"]
    job = data["jobs"][0]
    assert job["gate_passed"] is True
    assert job["gate_details"] == "scope ok; secrets clean"


def test_normalize_structured_context_and_non_dict_entries() -> None:
    data = normalize_workbench_snapshot(
        {
            "pending_decisions": [{"decision_id": "d1", "context_packet": {"k": "v"}}],
            "threads": [None, {"thread_id": "t1"}],
            "jobs": "not-a-list",
            "summary": None,
        }
    )
    assert '"k": "v"' in data["pending_decisions"][0]["context_packet"]
    assert len(data["threads"]) == 1
    assert data["threads"][0]["thread_id"] == "t1"
    assert data["jobs"] == []
    assert data["summary"]["jobs_total"] == 0


def test_build_handoff_prompt_decision_and_approval() -> None:
    assert (
        build_handoff_prompt("decision", "dec-123", "thr-456")
        == "Process pending relaypass decision dec-123 (thread thr-456) via MCP."
    )
    assert build_handoff_prompt("decision", "dec-123") == "Process pending relaypass decision dec-123 via MCP."
    assert (
        build_handoff_prompt("approval", "apr-789")
        == "Review pending relaypass approval apr-789 locally: relaypass approve apr-789"
    )
    assert (
        build_handoff_prompt("approval", "apr-789", "thr-456")
        == "Review pending relaypass approval apr-789 (thread thr-456) locally: relaypass approve apr-789"
    )
    for prompt in (
        build_handoff_prompt("decision", "dec-1\nnewline", "thr \n1"),
        build_handoff_prompt("approval", "apr-1\n"),
        build_handoff_prompt("other", "x-1"),
    ):
        assert "\n" not in prompt
        assert prompt.strip() == prompt


def test_build_decision_review_prompt_plain_text_and_options() -> None:
    full = build_decision_review_prompt(
        "dec-123",
        "thr-456",
        cwd="/workspace/app",
        expected_head="a8fa674",
    )
    assert full == (
        "Review pending relaypass decision dec-123 "
        "(thread thr-456, cwd /workspace/app, expected_head a8fa674) via MCP. "
        "Writeback authorized: submit one atomic relaypass_submit_decision call "
        "(with message_body, idempotency_key, and expected_head=a8fa674) and verify writeback_verified=true. "
        "Do not modify repo code or grant execution approval."
    )
    minimal = build_decision_review_prompt("dec-123")
    assert minimal == (
        "Review pending relaypass decision dec-123 via MCP. "
        "Writeback authorized: submit one atomic relaypass_submit_decision call "
        "(with message_body, idempotency_key, and expected_head) and verify writeback_verified=true. "
        "Do not modify repo code or grant execution approval."
    )
    readonly = build_decision_review_prompt(
        "dec-123",
        "thr-456",
        cwd="/workspace/app",
        expected_head="a8fa674",
        authorize_writeback=False,
    )
    assert readonly == (
        "Review pending relaypass decision dec-123 "
        "(thread thr-456, cwd /workspace/app, expected_head a8fa674) via MCP "
        "(read-only; do not write back, modify repo code, or grant execution approval)."
    )
    for prompt in (
        full,
        minimal,
        readonly,
        build_decision_review_prompt("dec-1\nline", "thr\t2", cwd="/repo\npath", expected_head="dead\nbeef"),
    ):
        assert "\n" not in prompt
        assert "`" not in prompt
        assert prompt.strip() == prompt


def test_render_self_contained_html5() -> None:
    output = render_workbench_html(_full_snapshot())
    assert output.startswith("<!DOCTYPE html>")
    assert "<html lang=\"en\">" in output
    assert "<meta charset=\"utf-8\">" in output
    assert "<script>" in output and "</script>" in output
    assert "<link" not in output
    assert "http://" not in output
    assert "https://" not in output
    assert "prefers-color-scheme" in output
    assert "localStorage" in output
    assert "data-copy" in output
    assert "dataset.copy" in output


def test_render_shows_kpis_inbox_threads_reviews_and_evidence() -> None:
    html = render_workbench_html(_full_snapshot())
    for expected in (
        "Pending Decisions",
        "Pending Approvals",
        "Active Threads",
        "External Reviews",
        "Jobs",
        "Priority Inbox",
        "Choose rollout strategy?",
        "Canary",
        "context payload",
        "+ added line",
        "Process pending relaypass decision dec-123 (thread thr-456) via MCP.",
        "Apply patch to main",
        "Touches one module",
        "relaypass approve apr-789",
        "relaypass reject apr-789",
        'data-copy="relaypass approve apr-789"',
        'data-copy="relaypass reject apr-789"',
        "Release prep",
        "thr-456",
        "job-111",
        "waiting_decision",
        "running",
        "public API",
        "audit log",
        "Collaboration State",
        "Execution State",
    ):
        assert expected in html
    assert 'class="pill pill-collab warn"' in html
    assert 'class="pill pill-exec info"' in html
    assert "CHANGES_REQUESTED" in html
    assert "reviewer-bot" in html
    assert "P1: missing guard" in html
    assert "P3: naming nit" in html
    assert "Blocking findings" in html
    assert "Advisory findings" in html
    assert "diff --git a/x b/x" in html
    assert "scope ok; secrets clean" in html
    assert "Gate PASS" in html
    assert '<details class="fold"><summary>Diff excerpt</summary>' in html
    assert '<details class="fold"><summary>Gate details</summary>' in html
    assert "Read-only snapshot" in html
    assert "v1.9.0" in html
    assert SNAPSHOT_SCHEMA_VERSION in html
    assert 'data-filter="all"' in html and 'data-filter="inbox"' in html


def test_render_empty_snapshot_states() -> None:
    html = render_workbench_html({})
    assert "Inbox is clear" in html
    assert "No collaboration threads recorded" in html
    assert "No external reviews recorded" in html
    assert "Read-only snapshot" in html


def test_render_unlinked_job_gate_evidence() -> None:
    snapshot = {
        "jobs": [
            {
                "job_id": "job-orphan",
                "state": "failed",
                "gate_passed": False,
                "gate_details": "scope violation",
                "diff_excerpt": "diff orphan",
            }
        ]
    }
    html = render_workbench_html(snapshot)
    assert "Job Gate Evidence" in html
    assert "job-orphan" in html
    assert "Gate FAIL" in html
    assert "scope violation" in html
    assert "diff orphan" in html


def test_render_escapes_all_user_data_xss() -> None:
    payload = '<script>alert("xss")</script>'
    attr_payload = '" onclick="evil()'
    snapshot = {
        "pending_decisions": [
            {
                "decision_id": "dec-1",
                "thread_id": "thr-1",
                "question": f"{payload} {attr_payload}",
                "options": [payload],
                "context_packet": payload,
                "diff_excerpt": payload,
                "requested_by": attr_payload,
            }
        ],
        "pending_approvals": [
            {
                "approval_id": "apr-1",
                "action": attr_payload,
                "summary": f"{payload} {attr_payload}",
                "requested_by": payload,
            }
        ],
        "threads": [
            {
                "thread_id": "thr-1",
                "title": f"{payload} {attr_payload}",
                "goal": payload,
                "cwd": payload,
                "must_preserve": [payload, attr_payload],
                "updated_at": attr_payload,
            }
        ],
        "external_reviews": [
            {
                "review_id": "rev-1",
                "job_id": "job-1",
                "reviewer": payload,
                "summary": attr_payload,
                "verdict": "CHANGES_REQUESTED",
                "blocking_findings": [f"{payload} {attr_payload}"],
                "findings": [payload],
            }
        ],
        "jobs": [
            {
                "job_id": "job-1",
                "state": "failed",
                "diff_excerpt": f"{payload} {attr_payload}",
                "gate_details": payload,
            }
        ],
    }
    html = render_workbench_html(snapshot, title=f'Title {payload}')
    assert "<script>alert" not in html
    assert '" onclick="evil()' not in html
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html
    assert "&quot; onclick=&quot;evil()" in html
    assert "<title>" in html and "&lt;script&gt;" in html
    assert html.count("<script>") == 1


def test_render_decision_card_has_dual_copy_buttons_with_thread_cwd() -> None:
    html = render_workbench_html(_full_snapshot())
    short_prompt = build_handoff_prompt("decision", "dec-123", "thr-456")
    writeback_prompt = build_decision_review_prompt("dec-123", "thr-456", cwd="/workspace/app")
    assert f'<code class="prompt">{short_prompt}</code>' in html
    assert f'data-copy="{short_prompt}">Copy</button>' in html
    assert f'data-copy="{writeback_prompt}" data-label="Copy writeback">Copy writeback</button>' in html
    assert "button.dataset.label || 'Copy'" in html

    without_thread = render_workbench_html({"pending_decisions": [{"decision_id": "dec-solo", "question": "Solo?"}]})
    solo_writeback = build_decision_review_prompt("dec-solo")
    assert f'data-copy="{solo_writeback}" data-label="Copy writeback">Copy writeback</button>' in without_thread


def test_render_escapes_ids_in_copy_attributes() -> None:
    evil_id = 'apr-1" onclick="evil()'
    evil_cwd = '/repo/" onclick="evil()'
    snapshot = {
        "pending_approvals": [{"approval_id": evil_id, "action": "do it"}],
        "pending_decisions": [{"decision_id": 'dec-1" onclick="evil()', "thread_id": "thr-1", "question": "check"}],
        "threads": [{"thread_id": "thr-1", "cwd": evil_cwd}],
    }
    html = render_workbench_html(snapshot)
    assert '" onclick="evil()' not in html
    assert "data-copy=\"relaypass approve apr-1&quot; onclick=&quot;evil()\"" in html
    assert "dec-1&quot; onclick=&quot;evil() (thread thr-1, cwd /repo/&quot; onclick=&quot;evil())" in html


def test_normalize_decision_includes_scoped_fields_only_when_present() -> None:
    data = normalize_workbench_snapshot({
        "pending_decisions": [
            {"decision_id": "d1", "review_target": " a1b2c3d ", "scope_paths": ["scripts/a.py", "", None]},
            {"decision_id": "d2"},
            {"decision_id": "d3", "review_target": "   ", "scope_paths": []},
            {"decision_id": "d4", "review_target": None, "scope_paths": [""]},
        ]
    })
    scoped = data["pending_decisions"][0]
    assert scoped["review_target"] == "a1b2c3d"
    assert scoped["scope_paths"] == ["scripts/a.py"]
    for item in data["pending_decisions"][1:]:
        assert "review_target" not in item
        assert "scope_paths" not in item


def test_build_decision_review_prompt_scoped_target_and_scope_paths() -> None:
    prompt = build_decision_review_prompt(
        "dec-1", "thr-1", review_target="a1b2c3d", scope_paths=["scripts/a.py", "tests/test_a.py"]
    )
    assert prompt == (
        "Review pending relaypass decision dec-1 "
        "(thread thr-1, review_target a1b2c3d, scope_paths scripts/a.py, tests/test_a.py) via MCP. "
        "Writeback authorized: submit one atomic relaypass_submit_decision call "
        "(with message_body, idempotency_key, and review_target=a1b2c3d, scope_paths) "
        "and verify writeback_verified=true. "
        "Do not modify repo code or grant execution approval."
    )

    many = [f"p{i}.py" for i in range(1, 8)]
    many_prompt = build_decision_review_prompt("dec-2", review_target="a1b2c3d", scope_paths=many)
    assert "scope_paths p1.py, p2.py, p3.py, p4.py, p5.py (+2 more)" in many_prompt
    assert "p6.py" not in many_prompt
    assert "p7.py" not in many_prompt

    with_head = build_decision_review_prompt(
        "dec-3", "thr-1", review_target="a1b2c3d", scope_paths=["scripts/a.py"], expected_head="d4e5f6a"
    )
    assert "review_target a1b2c3d, scope_paths scripts/a.py, expected_head d4e5f6a" in with_head
    assert "and review_target=a1b2c3d, scope_paths, expected_head=d4e5f6a)" in with_head

    readonly = build_decision_review_prompt(
        "dec-1", review_target="a1b2c3d", scope_paths=["scripts/a.py"], authorize_writeback=False
    )
    assert readonly == (
        "Review pending relaypass decision dec-1 "
        "(review_target a1b2c3d, scope_paths scripts/a.py) via MCP "
        "(read-only; do not write back, modify repo code, or grant execution approval)."
    )
    assert "Writeback authorized" not in readonly

    dirty = build_decision_review_prompt(
        "dec-4",
        "thr-1",
        review_target="a1b2\nc3d\t",
        scope_paths=["scripts/\na.py", "scripts\tb.py", "scripts`c.py"],
        expected_head="d4e5\nf6a",
    )
    assert "\n" not in dirty
    assert "\t" not in dirty
    assert "`" not in dirty
    assert "review_target a1b2 c3d" in dirty
    assert "scope_paths scripts/ a.py, scripts b.py, scriptsc.py" in dirty
    assert "expected_head d4e5 f6a" in dirty


def test_render_decision_card_includes_target_metadata_and_scoped_writeback_prompt() -> None:
    snapshot = {
        "pending_decisions": [
            {
                "decision_id": "dec-scoped",
                "thread_id": "thr-scoped",
                "question": "Approve scoped?",
                "review_target": "a1b2c3d",
                "scope_paths": ["scripts/a.py", "tests/test_a.py"],
            }
        ],
        "threads": [{"thread_id": "thr-scoped", "cwd": "/repo"}],
    }
    html = render_workbench_html(snapshot)
    assert "<span>target <code>a1b2c3d</code></span>" in html
    prompt = build_decision_review_prompt(
        "dec-scoped",
        "thr-scoped",
        cwd="/repo",
        review_target="a1b2c3d",
        scope_paths=["scripts/a.py", "tests/test_a.py"],
        authorize_writeback=True,
    )
    assert "review_target=a1b2c3d" in prompt
    assert f'data-copy="{prompt}" data-label="Copy writeback">Copy writeback</button>' in html


def test_render_decision_scoped_fields_escape_xss_payloads() -> None:
    payload = '<script>alert("xss")</script>'
    attr_payload = '" onclick="evil()'
    snapshot = {
        "pending_decisions": [
            {
                "decision_id": "dec-xss",
                "thread_id": "thr-xss",
                "question": "Scoped?",
                "review_target": f"{payload}{attr_payload}",
                "scope_paths": [f"{payload}{attr_payload}", "scripts/ok.py"],
            }
        ],
        "threads": [{"thread_id": "thr-xss", "cwd": "/repo"}],
    }
    html = render_workbench_html(snapshot)
    assert "<script>alert" not in html
    assert '" onclick="evil()' not in html
    assert html.count("<script>") == 1
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html
    assert "&quot; onclick=&quot;evil()" in html
